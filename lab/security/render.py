#!/usr/bin/env python3
"""Render the lab tac_plus-ng and OpenBao configs from an explicit JSON input. No defaults for design values.

  python3 lab/security/render.py tacacs --input in.json --output tac_plus-ng.cfg
  python3 lab/security/render.py openbao --input in.json --output config.hcl

A missing or unknown input key, or an empty or malformed value, is an error (strict render). Secrets are never in
the input: only reference names, which become __SECRET_<ref>__ tokens that the lab entrypoint fills from the vault.

Parse check for the rendered tac_plus-ng file (run locally; replace the tokens first, e.g. with dummy values):
  tac_plus-ng -P <cfg>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import jinja2

HERE = Path(__file__).resolve().parent
TEMPLATES = {"tacacs": HERE / "tacacs" / "tac_plus-ng.cfg.j2", "openbao": HERE / "openbao" / "config.hcl.j2"}
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_PATH = re.compile(r"/[A-Za-z0-9_./-]+")
_ADDR = re.compile(r"[0-9a-fA-F:.]+(/\d{1,3})?")
_HOSTPORT = re.compile(r"[A-Za-z0-9_.:\[\]-]+")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}")  # digest-pinned only, never a tag
_URL = re.compile(r"https?://[A-Za-z0-9_.:\[\]-]+")

SPEC = {
    "tacacs": {"image": "image", "listen_port": "port", "authn_log": "path", "authz_log": "path", "acct_log": "path",
               "roles": {"admin": "name", "readonly": "name"},
               "clients": [{"name": "name", "address": "addr", "key_ref": "name"}],
               "users": [{"name": "name", "role": "role", "password_ref": "name"}]},
    "openbao": {"image": "image", "api_addr": "url", "cluster_addr": "url", "listen_address": "hostport",
                "storage_path": "path", "node_id": "name", "ui": "bool", "tls_disable": "bool"},
}
TLS_FILES = {"tls_cert_file": "path", "tls_key_file": "path"}  # required when tls_disable is false


class RenderError(Exception):
    pass


CHECKS = {
    "port": lambda x: isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 65535,
    "bool": lambda x: isinstance(x, bool),
    "name": lambda x: isinstance(x, str) and bool(_NAME.fullmatch(x)),
    "path": lambda x: isinstance(x, str) and bool(_PATH.fullmatch(x)),
    "addr": lambda x: isinstance(x, str) and bool(_ADDR.fullmatch(x)),
    "image": lambda x: isinstance(x, str) and bool(_IMAGE.fullmatch(x)),
    "hostport": lambda x: isinstance(x, str) and bool(_HOSTPORT.fullmatch(x)),
    "url": lambda x: isinstance(x, str) and bool(_URL.fullmatch(x)),
    "role": lambda x: x in ("admin", "readonly"),
}


def _validate(spec, data, where: str) -> None:
    if isinstance(spec, dict):
        if not isinstance(data, dict):
            raise RenderError(f"{where}: want an object")
        missing, extra = set(spec) - set(data), set(data) - set(spec)
        if missing or extra:
            raise RenderError(f"{where}: missing {sorted(missing)} unknown {sorted(extra)}")
        for k, s in spec.items():
            _validate(s, data[k], f"{where}.{k}")
    elif isinstance(spec, list):
        if not isinstance(data, list) or not data:
            raise RenderError(f"{where}: want a non-empty list")
        for i, item in enumerate(data):
            _validate(spec[0], item, f"{where}[{i}]")
    elif not CHECKS[spec](data):
        raise RenderError(f"{where}: bad or empty value")


def image_ref(data: dict) -> str:
    """The digest-pinned container image of an input, validated."""
    _validate({"image": "image"}, {"image": data.get("image") if isinstance(data, dict) else None}, "$")
    return data["image"]


def render(kind: str, data: dict) -> str:
    if kind not in TEMPLATES:
        raise RenderError(f"unknown kind {kind!r}")
    spec = dict(SPEC[kind])
    if kind == "openbao":
        if not isinstance(data, dict) or "tls_disable" not in data:
            raise RenderError("$.tls_disable: missing")
        if data["tls_disable"] is False:
            spec.update(TLS_FILES)
    _validate(spec, data, "$")
    if kind == "tacacs" and data["roles"]["admin"] == data["roles"]["readonly"]:
        raise RenderError("$.roles: admin and readonly must differ")
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True,
                             keep_trailing_newline=True)
    return env.from_string(TEMPLATES[kind].read_text()).render(**data)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=sorted(TEMPLATES))
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--print-image", action="store_true", help="also print the digest-pinned image of the input")
    a = ap.parse_args(argv)
    try:
        data = json.loads(Path(a.input).read_text())
        text = render(a.kind, data)
        image = image_ref(data)
    except (RenderError, jinja2.TemplateError, ValueError, OSError) as e:
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    Path(a.output).write_text(text)
    if a.print_image:
        print(image)
    return 0


if __name__ == "__main__":
    sys.exit(main())
