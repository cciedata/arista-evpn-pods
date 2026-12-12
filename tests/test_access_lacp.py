"""Fast LACP on every host-facing (access, ESI) port-channel member, rate from FabricDesign.access_lacp_rate, rendered as
the EOS 4.36.2F member command `lacp timer <rate>`; lab POD-3 checks the rendered rate on the H2 members and bounds a
carrier-keeping member failure by 3 x the LACP interval of that rate. Runs under pytest."""
import copy
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import render_harness as H  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import traffic as T  # noqa: E402

FX = ROOT / "tests/fixtures/fullab/traffic"
LEAVES = [f"DC1-POD01-L{i}" for i in range(1, 9)]
BORDER = ["DC1-BORDER-SL1", "DC1-BORDER-BL1", "DC1-BORDER-EDGE1", "DC1-BORDER-DCI1", "DC1-BORDER-DMZ1"]


def fixture(name):
    return json.loads((ROOT / f"tests/fixtures/config_{name}.json").read_text())


def design(fx):
    return fx["data"]["FabricDesign"]["edges"][0]["node"]


def render(fx):
    return H.render(fx["transform"], fx["data"])


def renders(fx):
    try:
        render(fx)
        return True
    except Exception:  # noqa: BLE001 - the template stops the render with an undefined name / fail()
        return False


def blocks(text):
    """{interface name: body lines} of a rendered config."""
    return {m.group(1): m.group(2).splitlines() for m in re.finditer(r"^interface (\S+)\n((?:   .*\n)*)", text, re.M)}


def access_members(fx):
    dev = fx["data"]["DcimDevice"]["edges"][0]["node"]
    return sorted(i["node"]["name"]["value"] for i in dev["interfaces"]["edges"]
                  if i["node"]["role"]["value"] == "access" and i["node"]["status"]["value"] != "free")


# ---------------------------------------------------------------- design + query

def test_design_attribute_from_infrahub():
    schema = yaml.safe_load((ROOT / "schemas/design.yml").read_text())
    node = next(n for n in schema["nodes"] if n["name"] == "Design")
    a = next(x for x in node["attributes"] if x["name"] == "access_lacp_rate")
    assert a["kind"] == "Text" and a["optional"] is True and "default_value" not in a and "" in a["description"]
    objs = yaml.safe_load((ROOT / "objects/07-design.yml").read_text())
    rows = objs["spec"]["data"]
    assert [r["access_lacp_rate"] for r in rows if "access_lacp_rate" in r] == ["fast"]
    assert re.search(r"^\s+access_lacp_rate \{ value \}$", (ROOT / "queries/leaf_config.gql").read_text(), re.M)
    assert re.search(r"^\s+access_lacp_rate \{ value \}$", (ROOT / "queries/border_pod_config.gql").read_text(), re.M)


# ---------------------------------------------------------------- render

@pytest.mark.parametrize("name", LEAVES)
def test_every_access_member_renders_lacp_timer(name):
    fx = fixture(name)
    want = design(fx)["access_lacp_rate"]["value"]
    b = blocks(render(fx))
    members = access_members(fx)
    assert members
    for m in members:
        body = b[m]
        i = next(k for k, ln in enumerate(body) if ln.startswith("   channel-group "))
        assert body[i + 1] == f"   lacp timer {want}", (m, body)
    others = [n for n, body in b.items() if n not in members and any(ln.startswith("   lacp timer") for ln in body)]
    assert others == []          # not on fabric ports, Port-Channel heads, loopbacks, SVIs


def test_rate_follows_the_design_value():
    fx = fixture("DC1-POD01-L1")
    design(fx)["access_lacp_rate"]["value"] = "normal"
    text = render(fx)
    assert text.count("   lacp timer normal\n") == len(access_members(fx)) and "lacp timer fast" not in text


@pytest.mark.parametrize("bad", [None, "", "slow", "FAST", "1"])
def test_template_refuses_bad_rate(bad):
    fx = fixture("DC1-POD01-L1")
    design(fx)["access_lacp_rate"]["value"] = bad
    assert not renders(fx)
    fx = fixture("DC1-POD01-L1")
    del design(fx)["access_lacp_rate"]
    assert not renders(fx)


def esi_members(text):
    """Members of a port-channel in a rendered config (lines with channel-group)."""
    return {n: body for n, body in blocks(text).items() if any(ln.startswith("   channel-group ") for ln in body)}


@pytest.mark.parametrize("name", ["DC1-BORDER-SL1", "DC2-BORDER-SL1"])
def test_every_firewall_esi_member_renders_lacp_timer(name):
    """Every host-facing ESI member, the firewall members on the service leaves included (schemas/design.yml)."""
    fx = fixture(name)
    want = design(fx)["access_lacp_rate"]["value"]
    text = render(fx)
    assert text == (ROOT / f"tests/expected-configs/{name}.cfg").read_text()
    members = esi_members(text)
    assert members
    for m, body in members.items():
        i = next(k for k, ln in enumerate(body) if ln.startswith("   channel-group "))
        assert body[i + 1] == f"   lacp timer {want}", (m, body)
    assert text.count("   lacp timer ") == len(members)
    fx2 = copy.deepcopy(fx)
    design(fx2)["access_lacp_rate"]["value"] = "normal"
    assert render(fx2).count("   lacp timer normal\n") == len(members)
    for bad in (None, "slow"):
        fx2 = copy.deepcopy(fx)
        design(fx2)["access_lacp_rate"]["value"] = bad
        assert not renders(fx2), bad


@pytest.mark.parametrize("name", [n for n in BORDER if n != "DC1-BORDER-SL1"] + ["DC1-POD01-S1", "DC1-SS1A"])
def test_no_lacp_timer_without_a_port_channel_member(name):
    text = (ROOT / f"tests/expected-configs/{name}.cfg").read_text()
    assert not esi_members(text) and "lacp timer" not in text


# ---------------------------------------------------------------- lab POD-3

@pytest.fixture(scope="module")
def plan():
    return T.build_plan(F.load_configs(FX / "configs"), json.loads((FX / "lab_topology_input.json").read_text()),
                        json.loads((FX / "inventory.json").read_text()), T.load_lab(),
                        json.loads((FX / "mon-net.json").read_text())["reserved"])


DESIGN = {"failover_max_loss_ms": 1000, "access_lacp_rate": "fast"}
PC_UP = {"interfaces": {"Port-Channel1": {"lineProtocolStatus": "up"}}}
BOND = ("Bonding Mode: IEEE 802.3ad Dynamic link aggregation\n\n802.3ad info\nLACP active: on\nLACP rate: fast\n"
        "Slave Interface: eth1\nMII Status: up\nAggregator ID: 1\nSlave Interface: eth2\nMII Status: up\nAggregator ID: 1\n")


def member_ev(plan, lost, shut):
    ks = [f"{x['leaf']}|{x['pc']}" for x in plan["hosts"]["h2"]["links"]]
    return {"pc_after": {k: PC_UP for k in ks}, "bond_after": BOND,
            "meter": {"sent": 3000, "received": 3000 - lost // 10, "missing": lost // 10, "lost_ms": lost, "longest_gap_ms": lost},
            "shut": {"iface": "eth1", "leaf": "DC1-POD01-L3", "leaf_iface": "Ethernet1", "eth": "eth1", **shut},
            "tx_after_shut": {"eth1": 0, "eth2": 2000}}


CUT = {"method": "host-link-down", "leaf_carrier_after": "0", "host_slave_mii_after": "down"}     # phase 1 (fc3dae1)
KEEP = {"method": "eos-shutdown", "host_carrier_after": "1", "leaf_carrier_after": "1"}           # phase 2


def ev(plan, keep_lost=2900, **kw):
    ks = [f"{x['leaf']}|{x['pc']}" for x in plan["hosts"]["h2"]["links"]]
    ph = {"pc_before": {k: PC_UP for k in ks}, "bond_before": BOND, **member_ev(plan, 300, CUT),
          "keep": member_ev(plan, keep_lost, KEEP), "bond_rate": {"bond": "bond0", "want": "fast", "sysfs": "fast"}}
    ph.update(kw)
    return ph


def st(rows):
    return {n: s for n, s, _ in rows}


def test_plan_reads_the_rendered_rate(plan):
    h2 = plan["hosts"]["h2"]
    assert [(x["leaf"], x["eos_iface"], x["lacp_timer"]) for x in h2["links"]] == [
        ("DC1-POD01-L3", "Ethernet1", "fast"), ("DC1-POD01-L4", "Ethernet1", "fast")]
    assert h2["lacp_rate"] == "fast"


def test_host_rate_and_limit():
    assert T.lacp_limit_ms("fast") == 3000 and T.lacp_limit_ms("normal") == 90000 and T.lacp_limit_ms(None) is None
    one = {"lacp": True, "lacp_timer": "fast"}
    assert T.host_lacp_rate([one, one]) == "fast"
    assert T.host_lacp_rate([{"lacp": True, "lacp_timer": "normal"}]) == "slow"
    assert T.host_lacp_rate([{"lacp": True, "lacp_timer": None}]) is None           # old render: kernel default
    with pytest.raises(ValueError):
        T.host_lacp_rate([one, {"lacp": True, "lacp_timer": "normal"}])
    with pytest.raises(ValueError):
        T.host_lacp_rate([one, {"lacp": True, "lacp_timer": None}])


class RecDk:
    """Docker stub: records every script; the bond's sysfs lacp_rate reads as `sysfs`."""

    def __init__(self, sysfs="fast 1"):
        self.calls, self.sysfs = [], sysfs

    def sh(self, node, script, timeout=120, check=True):
        self.calls.append(script)
        return self.sysfs + "\n" if script.startswith("cat /sys/class/net/bond0/bonding/lacp_rate") else ""


def test_host_setup_sets_the_bond_rate_at_creation_not_on_a_live_bond(plan):
    """Lab: `ip link set bond0 type bond lacp_rate fast` on a live (up, enslaved) bond left it at slow. The rate is now
    given when the bond is created, and an existing bond with another rate is set down before the change."""
    dk = RecDk()
    got = T.host_setup(dk, plan["hosts"]["h2"], [], {"host_prep": []}, None)
    lines = dk.calls[0].split(" && ")
    add = next(ln for ln in lines if "ip link add bond0 type bond" in ln)
    assert "ip link add bond0 type bond mode 802.3ad lacp_rate fast;" in add      # created with the rate
    fix = next(ln for ln in lines if "type bond lacp_rate fast" in ln and "ip link add" not in ln)
    assert "cat /sys/class/net/bond0/bonding/lacp_rate" in fix and "ip link set bond0 down" in fix
    assert fix.index("ip link set bond0 down") < fix.index("ip link set bond0 type bond lacp_rate fast")
    i_fix = lines.index(fix)
    assert all(lines.index(ln) > i_fix for ln in lines if ln == "ip link set bond0 up")      # up only after the rate
    assert not any(ln == "ip link set bond0 type bond lacp_rate fast" for ln in lines)       # never on a live bond
    assert got == {"bond": "bond0", "want": "fast", "sysfs": "fast"}


def test_host_setup_reads_back_the_rate(plan):
    assert T.host_setup(RecDk("slow 0"), plan["hosts"]["h2"], [], {"host_prep": []}, None)["sysfs"] == "slow"
    assert T.host_setup(RecDk(""), plan["hosts"]["h2"], [], {"host_prep": []}, None)["sysfs"] is None
    assert T.bond_sysfs_rate("fast 1\n") == "fast" and T.bond_sysfs_rate("slow 0") == "slow"
    assert T.bond_sysfs_rate("cat: x: No such file or directory") is None and T.bond_sysfs_rate(None) is None


def test_pod3_fails_when_the_host_rate_did_not_take_effect(plan):
    """The bond reads slow: the phase FAILs with that cause and judges no loss (meaningless at the wrong rate)."""
    rows = T.pod3(plan, ev(plan, bond_rate={"bond": "bond0", "want": "fast", "sysfs": "slow"}), DESIGN)
    s = st(rows)
    name = "H2 bond lacp_rate = fast set while the bond is down (sysfs bonding/lacp_rate)"
    assert s[name] == "FAIL" and T.row_status(rows) == "FAIL"
    assert not any(n.startswith("carrier kept:") or n.startswith("loss during") for n in s)
    d = dict((n, x) for n, _, x in rows)[name]
    assert "reads slow" in d and "loss not measured" in d


@pytest.mark.parametrize("br", [None, {}, {"bond": "bond0", "want": "fast", "sysfs": None}])
def test_pod3_fails_closed_without_the_rate_reading(plan, br):
    ph = ev(plan)
    if br is None:
        del ph["bond_rate"]
    else:
        ph["bond_rate"] = br
    s = st(T.pod3(plan, ph, DESIGN))
    assert s["H2 bond lacp_rate = fast set while the bond is down (sysfs bonding/lacp_rate)"] == "FAIL"


def test_pod3_pass(plan):
    rows = T.pod3(plan, ev(plan), DESIGN)
    assert T.row_status(rows) == "PASS", [r for r in rows if r[1] != "PASS"]
    s = st(rows)
    assert s["carrier kept: loss <= 3 x LACP fast interval (3000 ms)"] == "PASS"
    assert s["carrier kept: measured loss"] == "RECORD"
    assert s["DC1-POD01-L3 Ethernet1 (Port-Channel1 member) renders lacp timer = access_lacp_rate"] == "PASS"
    assert s["H2 bond lacp_rate = fast set while the bond is down (sysfs bonding/lacp_rate)"] == "PASS"


def test_pod3_carrier_kept_loss_above_three_intervals_fails(plan):
    s = st(T.pod3(plan, ev(plan, keep_lost=3010), DESIGN))
    assert s["carrier kept: loss <= 3 x LACP fast interval (3000 ms)"] == "FAIL"


def test_pod3_fails_without_the_design_key(plan):
    s = st(T.pod3(plan, ev(plan), {"failover_max_loss_ms": 1000}))
    assert s["access_lacp_rate in the design JSON"] == "FAIL"


def test_pod3_fails_on_the_old_render(plan):
    old = copy.deepcopy(plan)
    for x in old["hosts"]["h2"]["links"]:
        x["lacp_timer"] = None
    rows = T.pod3(old, ev(plan), DESIGN)
    s = st(rows)
    assert s["DC1-POD01-L4 Ethernet1 (Port-Channel1 member) renders lacp timer = access_lacp_rate"] == "FAIL"
    assert T.row_status(rows) == "FAIL"


def test_pod3_fails_when_the_case_is_not_carrier_keeping(plan):
    bad = ev(plan)
    name = "carrier kept: carrier kept on both member ends (eos-shutdown)"
    for end in ("host_carrier_after", "leaf_carrier_after"):
        bad = ev(plan)
        bad["keep"]["shut"][end] = "0"
        assert st(T.pod3(plan, bad, DESIGN))[name] == "FAIL"
    bad = ev(plan)
    bad["keep"]["shut"]["method"] = "host-link-down"
    assert st(T.pod3(plan, bad, DESIGN))[name] == "FAIL"
    assert T.row_status(T.pod3(plan, ev(plan, keep=None), DESIGN)) == "FAIL"


def test_pod3_fails_on_a_slow_host_bond(plan):
    s = st(T.pod3(plan, ev(plan, bond_before=BOND.replace("LACP rate: fast", "LACP rate: slow")), DESIGN))
    assert s["H2 bond LACP rate = fast (host side of the rendered lacp timer fast)"] == "FAIL"


def test_pod3_keeps_the_host_end_cut_phase(plan):
    """Phase 1 (fc3dae1 host-end cut, failover_max_loss_ms) is still judged next to phase 2."""
    s = st(T.pod3(plan, ev(plan, shut={**ev(plan)["shut"], "leaf_carrier_after": "1"}), DESIGN))
    assert s["the member failure is a link loss on both ends (host slave down, leaf port lost carrier)"] == "FAIL"
    s = st(T.pod3(plan, ev(plan, meter={"sent": 3000, "received": 2800, "missing": 200, "lost_ms": 2000,
                                        "longest_gap_ms": 2000}), DESIGN))
    assert s["loss during the member shut <= failover_max_loss_ms (1000 ms)"] == "FAIL"
    assert T.MEMBER_DOWN.format(iface="eth2") == "ip link set eth2 down"


# ---------------------------------------------------------------- single-container check

class PreDk:
    """docker exec stub for bond-preproof: the bond reads `rate` after the build; build_rc != 0 raises."""

    def __init__(self, rate="fast 1", build_ok=True):
        self.calls, self.rate, self.build_ok = [], rate, build_ok

    def sh(self, node, script, timeout=120, check=True):
        self.calls.append((node, script))
        if "ip link add bond0" in script:
            if not self.build_ok:
                raise RuntimeError(f"{node}: 'x' rc 2: RTNETLINK answers: Operation not permitted")
            return ""
        if script.startswith("cat /sys/class/net/bond0/bonding/lacp_rate"):
            return self.rate + "\n" if len(self.calls) > 1 else ""
        return "Bonding Mode: IEEE 802.3ad Dynamic link aggregation\nLACP rate: fast\n" if "proc/net" in script else ""


TLAB = T.load_lab()


def test_bond_preproof_uses_the_pod3_bond_lines_and_passes_on_the_rate():
    dk = PreDk()
    rs = T.bond_preproof(dk, "fullabpp-host", "fast", TLAB)
    assert T.row_status(rs) == "PASS", rs
    build = next(s for _, s in dk.calls if "ip link add bond0" in s).split(" && ")
    want = T.bond_lines(TLAB["host_bond"], TLAB["host_ifaces"], "fast")
    assert build[1:1 + len(want)] == want                          # the same lines the POD-3 setup sends
    assert build[0].endswith("|| ip link add eth1 type veth peer name eth2")
    assert all(n == "fullabpp-host" for n, _ in dk.calls)


def test_host_setup_and_preproof_share_the_bond_lines(plan):
    dk = RecDk()
    T.host_setup(dk, plan["hosts"]["h2"], [], {"host_prep": []}, None)
    lines = dk.calls[0].split(" && ")
    want = T.bond_lines("bond0", [x["iface"] for x in plan["hosts"]["h2"]["links"]], "fast")
    assert lines[:len(want)] == want


@pytest.mark.parametrize("rate,sysfs", [("fast", "slow 0"), ("normal", "fast 1"), ("fast", "")])
def test_bond_preproof_fails_when_the_rate_does_not_read_back(rate, sysfs):
    rs = T.bond_preproof(PreDk(sysfs), "h", rate, TLAB)
    assert T.row_status(rs) == "FAIL"


def test_bond_preproof_normal_maps_to_slow_and_bad_input_fails():
    assert T.row_status(T.bond_preproof(PreDk("slow 0"), "h", "normal", TLAB)) == "PASS"
    assert T.row_status(T.bond_preproof(PreDk(), "h", "medium", TLAB)) == "FAIL"
    rs = T.bond_preproof(PreDk(build_ok=False), "h", "fast", TLAB)
    assert T.row_status(rs) == "FAIL" and "Operation not permitted" in rs[0][2]


def test_bond_preproof_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(T.F, "Docker", lambda prefix, log: PreDk())
    rc = T.main(["bond-preproof", "--container", "fullabpp-host", "--rate", "fast", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0 and "RESULT bond-preproof: PASS" in out and (tmp_path / "bond-preproof.json").exists()
    monkeypatch.setattr(T.F, "Docker", lambda prefix, log: PreDk("slow 0"))
    assert T.main(["bond-preproof", "--container", "fullabpp-host", "--rate", "fast", "--out", str(tmp_path)]) == 1


# ---------------------------------------------------------------- R7: bond lines grouped, pre-existing bond, shell run

def run_bond_script(lines, fail_on):
    """Run the joined bond lines in bash with `ip` and `cat` stubbed: every `ip` call is logged; `ip ...` matching
    fail_on exits 1. Returns the logged ip calls."""
    import subprocess as sp
    stub = ('ip() { echo "ip $*" >> "$LOG"; case "$*" in ' + fail_on + ') return 1;; esac; return 0; }\n'
            'cat() { return 1; }\n')
    import tempfile
    with tempfile.NamedTemporaryFile("r", suffix=".log") as log:
        sp.run(["bash", "-c", stub + " && ".join(lines) + "; true"], env={"LOG": log.name, "PATH": "/usr/bin:/bin"},
               check=True)
        return [ln.strip() for ln in open(log.name)]


def test_bond_create_failure_never_sets_a_member_down():
    """lab lesson (`A || B && C` flapped bonds): when the bond cannot be created, no member is set down or moved."""
    calls = run_bond_script(T.bond_lines("bond0", ["eth1", "eth2"], "fast"), '"link show "*|"link add bond0"*')
    assert not any(c.startswith(("ip link set eth1", "ip link set eth2")) for c in calls), calls
    calls = run_bond_script(T.bond_lines("bond0", ["eth1", "eth2"], "fast"), '"link show "*|"link set bond0 type bond"*')
    assert not any(c.startswith(("ip link set eth1", "ip link set eth2")) for c in calls), calls


def test_bond_lines_happy_path_enslaves_each_member_once():
    calls = run_bond_script(T.bond_lines("bond0", ["eth1", "eth2"], "fast"), '"link show "*')                 # no bond yet
    assert calls[:2] == ["ip link show bond0", "ip link add bond0 type bond mode 802.3ad lacp_rate fast"]
    assert calls[-4:] == ["ip link set eth1 down", "ip link set eth1 master bond0", "ip link set eth2 down",
                          "ip link set eth2 master bond0"]
    assert all(ln.startswith("{ ") and ln.endswith("; }") for ln in T.bond_lines("bond0", ["eth1"], "fast"))


def test_bond_preproof_does_not_pass_on_a_bond_that_existed_before():
    """A bond already there before the run does not prove the create-time path: FAIL with that cause."""
    class Pre(PreDk):
        def sh(self, node, script, timeout=120, check=True):
            if script.startswith("cat /sys/class/net/bond0/bonding/lacp_rate") and not self.calls:
                self.calls.append((node, script))
                return "fast 1\n"
            return super().sh(node, script, timeout, check)
    dk = Pre()
    rs = T.bond_preproof(dk, "h", "fast", TLAB)
    assert T.row_status(rs) == "FAIL"
    assert any(s == "FAIL" and "no bond before the run" in n for n, s, _ in rs)
    assert not any("ip link add bond0" in sc for _, sc in dk.calls)                # nothing built over the old bond
