"""Checks for the lab host playbook: ansible syntax check (skipped when ansible is not installed) and
static idempotency rules that need no ansible."""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / "ansible"
TASKS = ANSIBLE / "roles" / "lab_host" / "tasks" / "main.yml"
ANSIBLE_AVAILABLE = importlib.util.find_spec("ansible") is not None and shutil.which("ansible-playbook") is not None
SHELL_MODULES = {"ansible.builtin.command", "ansible.builtin.shell", "ansible.builtin.raw", "command", "shell", "raw"}


def load_tasks(path: Path = TASKS) -> list[dict]:
    return yaml.safe_load(path.read_text())


def run_syntax_check() -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ansible-playbook", "--syntax-check", "-i", "ansible/inventory.example.yml", "ansible/lab-host.yml"],
        cwd=ROOT, capture_output=True, text=True)


@pytest.mark.skipif(not ANSIBLE_AVAILABLE, reason="ansible is not installed")
def test_playbook_syntax_check_passes() -> None:
    r = run_syntax_check()
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not ANSIBLE_AVAILABLE, reason="ansible is not installed")
def test_syntax_check_fails_on_a_broken_playbook(tmp_path: Path) -> None:
    broken = tmp_path / "broken.yml"
    broken.write_text("- hosts: all\n  tasks:\n    - ansible.builtin.no_such_module_xyz: {}\n")
    r = subprocess.run(["ansible-playbook", "--syntax-check", "-i", str(ROOT / "ansible/inventory.example.yml"), str(broken)],
                       capture_output=True, text=True)
    assert r.returncode != 0


def test_yaml_files_parse() -> None:
    for p in [ANSIBLE / "lab-host.yml", ANSIBLE / "inventory.example.yml", TASKS,
              ANSIBLE / "roles/lab_host/defaults/main.yml", ANSIBLE / "roles/lab_host/handlers/main.yml"]:
        assert yaml.safe_load(p.read_text()) is not None, p


def shell_task_problems(tasks: list[dict]) -> list[str]:
    """Command/shell tasks that would report a change on every run: no changed_when, no creates/removes, no when."""
    bad = []
    for t in tasks:
        mod = next((k for k in t if k in SHELL_MODULES), None)
        if mod is None:
            continue
        args = t[mod] if isinstance(t[mod], dict) else {}
        if "changed_when" not in t and "creates" not in args and "removes" not in args:
            bad.append(t.get("name", mod))
    return bad


def test_every_command_task_is_idempotent_by_design() -> None:
    assert shell_task_problems(load_tasks()) == []
    assert shell_task_problems(yaml.safe_load((ANSIBLE / "roles/lab_host/handlers/main.yml").read_text())) == []


def test_idempotency_check_catches_a_bare_command() -> None:            # negative control
    assert shell_task_problems([{"name": "bare", "ansible.builtin.command": "echo hi"}]) == ["bare"]


def test_ceos_import_is_gated_on_missing_tag_and_checksum() -> None:
    tasks = load_tasks()
    names = [t["name"] for t in tasks]
    imp = tasks[names.index("Import the cEOS image")]
    verify = tasks[names.index("Verify the cEOS image file before import")]
    assert names.index("Verify the cEOS image file before import") < names.index("Import the cEOS image")
    assert "lab_host_ceos_missing" in imp["when"]                      # skipped when the tag exists
    assert "lab_host_ceos_sha256" in str(verify["ansible.builtin.assert"])             # sha256 comes from a variable


def test_versions_and_file_names_are_variables_not_literals_in_tasks() -> None:
    text = TASKS.read_text()
    for literal in ("0.79.0", "4.36.2F", ".tar.xz", "frrouting"):
        assert literal not in text


def test_lab_user_has_no_default_and_root_is_refused() -> None:
    defaults = yaml.safe_load((ANSIBLE / "roles/lab_host/defaults/main.yml").read_text())
    assert defaults["lab_host_user"] == ""                              # no default that can resolve to root
    first = str(load_tasks()[0]["ansible.builtin.assert"]["that"])
    assert "lab_host_user | length > 0" in first and "lab_host_user != 'root'" in first
    inv = yaml.safe_load((ANSIBLE / "inventory.example.yml").read_text())
    host = inv["all"]["children"]["lab_hosts"]["hosts"]["lab-host-1"]
    assert host["lab_host_user"] not in ("", "root")
