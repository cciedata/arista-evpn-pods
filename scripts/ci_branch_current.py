#!/usr/bin/env python3
"""PR check: the PR head contains the tip of the base branch (branch is current).

  ci_branch_current.py --base origin/main --head HEAD [--repo DIR]

Exit 0 when `git merge-base --is-ancestor <base> <head>` holds; 1 when the base has commits the head lacks, or when
either ref cannot be resolved (fail closed: an unreadable ref is never 'current'). The checkout needs the base ref
(actions/checkout with fetch-depth: 0).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def check(repo: Path, base: str, head: str) -> tuple[bool, str]:
    shas = {}
    for ref in (base, head):
        r = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if r.returncode != 0:
            return False, f"cannot resolve {ref!r}"
        shas[ref] = r.stdout.strip()
    r = _git(repo, "merge-base", "--is-ancestor", shas[base], shas[head])
    if r.returncode == 0:
        return True, f"{head} ({shas[head][:12]}) contains {base} ({shas[base][:12]})"
    if r.returncode == 1:
        behind = _git(repo, "rev-list", "--count", f"{shas[head]}..{shas[base]}").stdout.strip()
        return False, f"{head} ({shas[head][:12]}) does not contain {base} ({shas[base][:12]}): {behind} commit(s) behind"
    return False, f"git merge-base failed: {r.stderr.strip()[:200]}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", required=True)
    ap.add_argument("--repo", type=Path, default=Path("."))
    a = ap.parse_args(argv)
    ok, why = check(a.repo, a.base, a.head)
    print(f"branch-current: {'PASS' if ok else 'FAIL'}: {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
