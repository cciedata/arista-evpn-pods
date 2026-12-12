"""scripts/ci_preproof.py: one cEOS for a pull-request check (lab.fullab.ops preproof) on a lab host."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_preproof as C  # noqa: E402

BRINGUP = {"images": {"arista_ceos": "ceos:9.9.9X"}, "cli_up_timeout_s": 900, "cli_try_timeout_s": 30}
OPS = {"drift_role": "leaf", "verify_poll_s": 10, "preproof": {"uplink": "Ethernet1"}}


def test_pick_first_device_of_the_role_without_variants():
    fixtures = sorted((ROOT / "tests" / "fixtures").glob("config_*.json"))
    name = C.pick(fixtures, "leaf")
    roles = {f.stem[7:]: json.loads(f.read_text())["data"]["DcimDevice"]["edges"][0]["node"]["role"]["value"]
             for f in fixtures}
    want = sorted(n for n, r in roles.items() if r == "leaf" and not n.endswith(("-TACACS2", "-STRETCHED")))[0]
    assert name == want
    with pytest.raises(ValueError, match="no fixture"):
        C.pick(fixtures, "no-such-role")


def test_boot_commands_use_the_lab_image_and_attach_the_data_port_before_start():
    cmds = C.boot_commands("ppr-123-1", BRINGUP, OPS)
    flat = [" ".join(c) for c in cmds]
    create = next(i for i, c in enumerate(flat) if c.startswith("docker create"))
    connect = next(i for i, c in enumerate(flat) if c.startswith("docker network connect"))
    start = next(i for i, c in enumerate(flat) if c.startswith("docker start"))
    assert create < connect < start
    assert "ceos:9.9.9X" in flat[create] and "--privileged" in cmds[create]
    assert cmds[0][:3] == ["docker", "network", "create"]


@pytest.mark.parametrize("name", ["", "a b", "x;rm", "A" * 70])
def test_bad_container_name_refused(name):
    with pytest.raises(ValueError):
        C.boot_commands(name, BRINGUP, OPS)


def test_teardown_commands_remove_container_and_network():
    flat = [" ".join(c) for c in C.teardown_commands("ppr-1")]
    assert flat == ["docker rm -f ppr-1", "docker network rm ppr-1-data"]


def test_run_stops_at_the_first_failure():
    seen = []

    def runner(cmd):
        seen.append(cmd)
        return 1 if cmd[1] == "create" else 0
    assert C.run_all([["docker", "network", "create", "n"], ["docker", "create", "x"], ["docker", "start", "x"]],
                     runner) == 1
    assert len(seen) == 2


def test_wait_uses_the_lab_readiness_knobs():
    class Cli:
        n = 0

        def eos_json(self, node, cmd):
            Cli.n += 1
            if Cli.n < 3:
                raise RuntimeError("not yet")
            return {"version": "9.9.9X"}
    t = [0.0]
    res = C.wait(Cli(), BRINGUP, OPS, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    assert res["ready"] and res["tries"] == 3
    res = C.wait(Cli.__new__(type("Never", (), {"eos_json": lambda *a: {}})), BRINGUP, OPS,
                 sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    assert not res["ready"]
