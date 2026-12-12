#!/usr/bin/env python3
"""Run a command with Day-2 secrets read from a file on the host that runs the push (never stored in GitHub).

  ci_host_env.py exec --file /etc/arista-pods/day2.env --keys INFRAHUB_TOKEN,EOS_USERNAME,EOS_PASSWORD,VAULT_TOKEN -- CMD...

The file holds KEY=value lines (optional single or double quotes around the value, '#' comments, blank lines); it is
parsed here, never sourced by a shell, so no line runs as code. It must be owned by the runner user and not readable
by group or others (mode 600 or 400). Every key named in --keys must be present and non-empty, else nothing runs.
The values go into the child's environment only, as the existing code reads them: lab.day2.nornir_run EOS_USERNAME /
EOS_PASSWORD, lab.day2.vault and Infrahub clients through --token-env / --vault-token-env (the variable's name).
The host fills the file from its OpenBao (scripts/openbao_bootstrap.py layout) or by hand; nothing here prints a value.
"""
from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from pathlib import Path

LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)")


class HostEnvError(Exception):
    pass


def _value(raw: str, key: str) -> str:
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    if any(c in v for c in "$`\"' "):
        raise HostEnvError(f"{key}: unquoted value with shell characters; quote it")
    return v


def load(path, keys) -> dict[str, str]:
    p = Path(path)
    try:
        st = p.stat()
    except FileNotFoundError:
        raise HostEnvError(f"secrets file {p} missing") from None
    if not str(path) or not stat.S_ISREG(st.st_mode):
        raise HostEnvError(f"secrets file {str(path)!r} is not a regular file")
    if st.st_uid != os.getuid():
        raise HostEnvError(f"secrets file {p}: owner uid {st.st_uid} is not the runner user {os.getuid()}")
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise HostEnvError(f"secrets file {p}: mode {stat.S_IMODE(st.st_mode):o} lets group or others read it (want 600)")
    vals: dict[str, str] = {}
    for n, line in enumerate(p.read_text().splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = LINE.fullmatch(line.strip())
        if not m:
            raise HostEnvError(f"secrets file {p}: line {n} is not KEY=value")
        val = _value(m.group(2), m.group(1))
        if "$(" in val or "`" in val:
            raise HostEnvError(f"secrets file {p}: line {n} holds command substitution")
        vals[m.group(1)] = val
    bad = [k for k in keys if not vals.get(k)]
    if bad:
        raise HostEnvError(f"secrets file {p}: keys missing or empty: {bad}")
    return {k: vals[k] for k in keys}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    cmd = argv[argv.index("--") + 1:] if "--" in argv else []
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["exec"])
    ap.add_argument("--file", type=Path, required=True)
    ap.add_argument("--keys", required=True)
    a = ap.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    try:
        if not cmd:
            raise HostEnvError("no command after --")
        env = {**os.environ, **load(a.file, [k for k in a.keys.split(",") if k])}
    except HostEnvError as e:
        print(f"host-env: FAIL: {e}", flush=True)
        return 1
    import subprocess
    return subprocess.run(cmd, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
