"""scripts/ci_branch_current.py: a PR head is current only when it contains the base branch tip."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_branch_current as C  # noqa: E402


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=cciedata", "-c", "user.email=ci@example.invalid",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a").write_text("a\n")
    git(tmp_path, "add", "a")
    git(tmp_path, "commit", "-q", "-m", "a")
    git(tmp_path, "checkout", "-q", "-b", "feature")
    (tmp_path / "b").write_text("b\n")
    git(tmp_path, "add", "b")
    git(tmp_path, "commit", "-q", "-m", "b")
    return tmp_path


def test_current_when_head_contains_base(repo):
    ok, why = C.check(repo, "main", "feature")
    assert ok, why


def test_stale_when_base_moved(repo):
    git(repo, "checkout", "-q", "main")
    (repo / "c").write_text("c\n")
    git(repo, "add", "c")
    git(repo, "commit", "-q", "-m", "c")
    ok, why = C.check(repo, "main", "feature")
    assert not ok and "does not contain" in why
    assert C.main(["--repo", str(repo), "--base", "main", "--head", "feature"]) == 1
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "--no-edit", "main")
    assert C.check(repo, "main", "feature")[0]
    assert C.main(["--repo", str(repo), "--base", "main", "--head", "feature"]) == 0


def test_unknown_ref_fails_closed(repo):
    ok, why = C.check(repo, "no-such-branch", "feature")
    assert not ok and "cannot resolve" in why
    assert C.main(["--repo", str(repo), "--base", "no-such-branch", "--head", "feature"]) == 1
