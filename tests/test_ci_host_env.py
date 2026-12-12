"""scripts/ci_host_env.py: Day-2 secrets live on the host that runs the push, never in GitHub; a command gets them in
its own environment only."""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_host_env as H  # noqa: E402

KEYS = ["EOS_USERNAME", "EOS_PASSWORD"]


def env_file(tmp_path, text="EOS_USERNAME=day2\nEOS_PASSWORD='p$w d'\n# comment\n\n", mode=0o600):
    f = tmp_path / "day2.env"
    f.write_text(text)
    f.chmod(mode)
    return f


def test_load_parses_without_a_shell(tmp_path):
    assert H.load(env_file(tmp_path), KEYS) == {"EOS_USERNAME": "day2", "EOS_PASSWORD": "p$w d"}


@pytest.mark.parametrize("mode", [0o640, 0o644, 0o604, 0o660])
def test_group_or_world_readable_file_refused(tmp_path, mode):
    with pytest.raises(H.HostEnvError, match="mode"):
        H.load(env_file(tmp_path, mode=mode), KEYS)


def test_missing_file_key_or_empty_value_refused(tmp_path):
    with pytest.raises(H.HostEnvError, match="missing"):
        H.load(tmp_path / "nope.env", KEYS)
    with pytest.raises(H.HostEnvError, match="EOS_PASSWORD"):
        H.load(env_file(tmp_path, "EOS_USERNAME=a\n"), KEYS)
    with pytest.raises(H.HostEnvError, match="EOS_PASSWORD"):
        H.load(env_file(tmp_path, "EOS_USERNAME=a\nEOS_PASSWORD=\n"), KEYS)


@pytest.mark.parametrize("line", ["export EOS_USERNAME=a", "EOS_USERNAME=$(id)", "EOS_USERNAME=`id`", "bad line",
                                  "1X=a"])
def test_shell_syntax_refused(tmp_path, line):
    with pytest.raises(H.HostEnvError):
        H.load(env_file(tmp_path, line + "\nEOS_PASSWORD=b\n"), KEYS)


def test_owner_must_be_the_runner_user(tmp_path, monkeypatch):
    f = env_file(tmp_path)
    monkeypatch.setattr(H.os, "getuid", lambda: os.stat(f).st_uid + 1)
    with pytest.raises(H.HostEnvError, match="owner"):
        H.load(f, KEYS)


def test_exec_gives_the_values_to_the_child_only(tmp_path, capfd):
    f = env_file(tmp_path)
    rc = H.main(["exec", "--file", str(f), "--keys", ",".join(KEYS), "--", sys.executable, "-c",
                 "import os; print(os.environ['EOS_USERNAME'], len(os.environ['EOS_PASSWORD']))"])
    assert rc == 0 and capfd.readouterr().out.strip().endswith("day2 5")
    assert "EOS_PASSWORD" not in os.environ


def test_exec_fails_closed_before_running(tmp_path, capfd):
    marker = tmp_path / "ran"
    rc = H.main(["exec", "--file", str(tmp_path / "nope.env"), "--keys", "A", "--", sys.executable, "-c",
                 f"open({str(marker)!r}, 'w')"])
    assert rc == 1 and not marker.exists() and "FAIL" in capfd.readouterr().out


def test_a_directory_or_empty_path_is_refused(tmp_path):
    for p in (tmp_path, Path("")):
        with pytest.raises(H.HostEnvError, match="regular file"):
            H.load(p, KEYS)
