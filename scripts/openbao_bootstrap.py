#!/usr/bin/env python3
"""Lab-only OpenBao bootstrap: init, unseal, enable a KV v2 mount, write secrets read from files.

  openbao_bootstrap.py init   --addr URL --shares N --threshold N --out-file F   (F mode 0600: unseal keys + root token)
  openbao_bootstrap.py unseal --addr URL --init-file F
  openbao_bootstrap.py mount  --addr URL --token-env VAR --mount PATH
  openbao_bootstrap.py put    --addr URL --token-env VAR --mount PATH --path P --field NAME=FILE [--field ...]

Every value is an argument; there are no defaults. Secret values are read from files (one value, trailing newline
stripped) and sent to the server; they are never printed. For the lab only: the init file holds the unseal keys and
root token in plain text, so use a throwaway directory and never commit it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]*")


class BootstrapError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BootstrapError(f"unexpected HTTP {code} redirect")


def call(addr: str, method: str, path: str, body: dict | None = None, token: str | None = None, timeout: float = 30.0):
    """JSON call to the server. Errors carry method, path and status only, never a body."""
    headers = {"Content-Type": "application/json", **({"X-Vault-Token": token} if token else {})}
    req = urllib.request.Request(addr.rstrip("/") + path, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise BootstrapError(f"{method} {path}: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise BootstrapError(f"{method} {path}: {type(e).__name__}") from None
    return json.loads(raw) if raw.strip() else {}


def _name(v: str, what: str) -> str:
    if not _NAME.fullmatch(v) or ".." in v:
        raise BootstrapError(f"bad {what}")
    return v


def do_init(addr: str, shares: int, threshold: int, out_file: Path, caller=None) -> None:
    if not 1 <= threshold <= shares:
        raise BootstrapError("want 1 <= threshold <= shares")
    try:  # open the output first: a bad path must stop us before init, or the keys would be lost
        fd = os.open(out_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as e:
        raise BootstrapError(f"cannot create {out_file} ({type(e).__name__}); init not run") from None
    with os.fdopen(fd, "w") as f:
        try:
            r = (caller or call)(addr, "PUT", "/v1/sys/init", {"secret_shares": shares, "secret_threshold": threshold})
            json.dump({"keys": r["keys"], "root_token": r["root_token"]}, f)
        except BaseException:
            f.close()
            out_file.unlink(missing_ok=True)  # init failed: leave no empty file blocking a retry
            raise


def do_unseal(addr: str, init_file: Path, caller=None) -> bool:
    keys = json.loads(init_file.read_text())["keys"]
    sealed = True
    for k in keys:
        sealed = (caller or call)(addr, "PUT", "/v1/sys/unseal", {"key": k}).get("sealed", True)
        if not sealed:
            break
    return not sealed


def do_mount(addr: str, token: str, mount: str, caller=None) -> None:
    body = {"type": "kv", "options": {"version": "2"}}
    (caller or call)(addr, "POST", f"/v1/sys/mounts/{_name(mount, 'mount')}", body, token)


def read_secret_file(path: Path) -> str:
    v = path.read_text().rstrip("\r\n")
    if not v:
        raise BootstrapError(f"secret file {path} is empty")
    return v


def do_put(addr: str, token: str, mount: str, path: str, fields: dict[str, Path], caller=None) -> None:
    data = {_name(k, "field"): read_secret_file(p) for k, p in fields.items()}
    if not data:
        raise BootstrapError("no fields given")
    (caller or call)(addr, "POST", f"/v1/{_name(mount, 'mount')}/data/{_name(path, 'path')}", {"data": data}, token)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("init", "unseal", "mount", "put"):
        p = sub.add_parser(name)
        p.add_argument("--addr", required=True)
        if name == "init":
            p.add_argument("--shares", type=int, required=True)
            p.add_argument("--threshold", type=int, required=True)
            p.add_argument("--out-file", type=Path, required=True)
        if name == "unseal":
            p.add_argument("--init-file", type=Path, required=True)
        if name in ("mount", "put"):
            p.add_argument("--token-env", required=True)
            p.add_argument("--mount", required=True)
        if name == "put":
            p.add_argument("--path", required=True)
            p.add_argument("--field", action="append", required=True, metavar="NAME=FILE")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "init":
            do_init(a.addr, a.shares, a.threshold, a.out_file)
        elif a.cmd == "unseal":
            if not do_unseal(a.addr, a.init_file):
                raise BootstrapError("still sealed after all keys")
        else:
            token = os.environ.get(a.token_env, "")
            if not token:
                raise BootstrapError(f"environment variable {a.token_env} is empty or missing")
            if a.cmd == "mount":
                do_mount(a.addr, token, a.mount)
            else:
                fields = {}
                for item in a.field:
                    k, sep, f = item.partition("=")
                    if not sep or not k or not f:
                        raise BootstrapError("--field wants NAME=FILE")
                    fields[k] = Path(f)
                do_put(a.addr, token, a.mount, a.path, fields)
    except (BootstrapError, OSError, KeyError, ValueError) as e:
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(f"{a.cmd} ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
