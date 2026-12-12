"""Write the collector login (gNMIc reads GNMIC_USERNAME and GNMIC_PASSWORD from its environment) to a mode-600 env file.

The user name comes from FabricDesign.telemetry_user; the password is read from the vault at
<prefix>/<site>/<telemetry_secret.path>, field telemetry_secret.field (KV v2, layout as lab/day2/vault.py). The password is never printed and never written inside the repository tree unless the file is git-ignored.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ENV_FILE = "gnmic.env"
USER_VAR = "GNMIC_USERNAME"
PASSWORD_VAR = "GNMIC_PASSWORD"


class EnvError(Exception):
    pass


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    except OSError:
        raise EnvError("git is not available, so the destination cannot be checked") from None


def check_destination(folder: Path) -> Path:
    """The env file path. Refuses a path inside a git work tree unless git ignores the file."""
    target = (Path(folder).resolve() / ENV_FILE)
    anchor = target.parent
    while not anchor.exists():
        anchor = anchor.parent
    top = _git(anchor, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return target  # not inside any git work tree
    if _git(anchor, "check-ignore", "-q", "--", str(target)).returncode != 0:
        raise EnvError(f"{target} is inside the repository {top.stdout.strip()} and not git-ignored; "
                       f"refusing to write a password there")
    return target


def read_password(client, site: str, secret: dict) -> str:
    data = client.read(f"{site}/{secret['path']}")
    pw = data.get(secret["field"])
    where = f"{site}/{secret['path']}"
    if not isinstance(pw, str) or not pw:
        raise EnvError(f"vault secret {where}: field {secret['field']!r} missing or empty")
    if "'" in pw or "\n" in pw or "\r" in pw or not pw.isprintable():
        raise EnvError(f"vault secret {where}: field {secret['field']!r} holds a character the env file cannot carry")
    return pw


def write_env(folder: Path, username: str, password: str) -> Path:
    if not username or "'" in username or "\n" in username:
        raise EnvError("telemetry user name is empty or holds a quote or line break")
    target = check_destination(folder)
    created = not target.parent.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    if created:  # a folder that was already there keeps its mode
        os.chmod(target.parent, 0o700)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(fd, 0o600)  # before any byte is written, also for a file that already existed
        f.truncate(0)
        f.write(f"{USER_VAR}='{username}'\n{PASSWORD_VAR}='{password}'\n")
    return target
