"""EVPN route count exporter (MON-6): Prometheus multi-target exporter over eAPI, Python standard library only.

  python3 evpn_exporter.py <config json>      (config = evpn-exporter.json of the monitoring render)

GET <path>?target=<host>:<port> runs one eAPI JSON-RPC runCmds (format json) on the target: 'enable' and the show
command of every route type of the config. The reply is one gauge <metric>{<type_label>="<route type>"} per route type,
value = number of keys of <count_key> in that command's result. Any eAPI or JSON error gives HTTP 500 (the scrape is
down, up == 0), never a partial or zero count. Login: GNMIC_USERNAME / GNMIC_PASSWORD from the environment (the
collector login file, monitoring/env.py). Nothing here is a design value: every value comes from the config file.
"""
from __future__ import annotations

import base64
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER_VAR, PASSWORD_VAR = "GNMIC_USERNAME", "GNMIC_PASSWORD"
_UNITS = {"ms": 1e-3, "s": 1, "m": 60, "h": 60 * 60}
TARGET = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):[0-9]+$")  # host:port or [v6]:port, nothing else
HEALTH = "/-/healthy"


class ScrapeError(Exception):
    pass


def seconds(text: str) -> float:
    parts = re.findall(r"(\d+)(ms|s|m|h)", text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise ValueError(f"not a duration: {text!r}")
    return sum(float(n) * _UNITS[u] for n, u in parts)


def request_body(cfg: dict) -> dict:
    return {"jsonrpc": "2.0", "method": "runCmds", "id": cfg["metric"],
            "params": {"version": 1, "format": "json", "cmds": ["enable", *cfg["route_types"].values()]}}


def counts(cfg: dict, reply: dict) -> dict[str, int]:
    """{route type: count} from a runCmds reply; refuses an error reply or a result without count_key."""
    if not isinstance(reply, dict) or "error" in reply:
        msg = (reply or {}).get("error", {}) if isinstance(reply, dict) else reply
        raise ScrapeError(f"eAPI error: {json.dumps(msg)[:300]}")
    res = reply.get("result")
    types = list(cfg["route_types"])
    if not isinstance(res, list) or len(res) != len(types) + 1:
        raise ScrapeError(f"eAPI result: want {len(types) + 1} results, got {type(res).__name__}")
    out = {}
    for t, r in zip(types, res[1:]):
        v = r.get(cfg["count_key"]) if isinstance(r, dict) else None
        if not isinstance(v, dict):
            raise ScrapeError(f"{t}: result has no {cfg['count_key']!r} object")
        out[t] = len(v)
    return out


def exposition(cfg: dict, c: dict[str, int]) -> str:
    m, t = cfg["metric"], cfg["type_label"]
    lines = [f"# HELP {m} EVPN routes per route type (keys of {cfg['count_key']}).", f"# TYPE {m} gauge"]
    lines += [f'{m}{{{t}="{k}"}} {v}' for k, v in c.items()]
    return "\n".join(lines) + "\n"


def scrape(cfg: dict, target: str, user: str, password: str, opener=None) -> str:
    if not TARGET.match(target or ""):
        raise ScrapeError(f"bad target {target!r}")
    url = f"{cfg['scheme']}://{target}/command-api"
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    req = urllib.request.Request(url, data=json.dumps(request_body(cfg)).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"})
    if opener is None:
        ctx = ssl.create_default_context()
        if not cfg["verify_tls"]:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=seconds(cfg["eapi_timeout"])) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise ScrapeError(f"{target}: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise ScrapeError(f"{target}: {getattr(e, 'reason', e)}") from None
    try:
        reply = json.loads(raw)
    except ValueError:
        raise ScrapeError(f"{target}: reply is not JSON") from None
    return exposition(cfg, counts(cfg, reply))


def handler(cfg: dict, user: str, password: str, opener=None):
    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, text: str) -> None:
            b = text.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):  # noqa: N802 - http.server API
            u = urllib.parse.urlsplit(self.path)
            if u.path == HEALTH:
                return self._send(200, "ok\n")
            if u.path != cfg["path"]:
                return self._send(404, "not found\n")
            target = urllib.parse.parse_qs(u.query).get("target", [""])[0]
            try:
                self._send(200, scrape(cfg, target, user, password, opener))
            except ScrapeError as e:
                self._send(500, f"scrape failed: {e}\n")

        def log_message(self, fmt, *args):  # one line per failed scrape only
            if len(args) > 1 and str(args[1]) != "200":
                sys.stderr.write(f"{self.address_string()} {fmt % args}\n")
    return H


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.splitlines()[2].strip(), file=sys.stderr)
        return 2
    cfg = json.loads(open(argv[1], encoding="utf-8").read())
    user, password = os.environ.get(USER_VAR), os.environ.get(PASSWORD_VAR)
    if not user or not password:
        print(f"{USER_VAR} / {PASSWORD_VAR} not set", file=sys.stderr)
        return 1
    seconds(cfg["eapi_timeout"])
    ThreadingHTTPServer(("", int(cfg["listen_port"])), handler(cfg, user, password)).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
