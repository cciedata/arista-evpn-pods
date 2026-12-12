#!/usr/bin/env python3
"""Switch transports for fabric checks: how show commands reach a switch.

  EapiTransport        eAPI (JSON-RPC over HTTPS) to each switch's management address.
  DockerExecTransport  docker exec into containerlab nodes (Cli for EOS, vtysh for FRR, ping for hosts).
  CliTransport         docker exec Cli with the eAPI transport's run() contract (lab default).

Both give the same read interface:
  eos_json(node, cmd) -> parsed JSON
  eos_text(node, cmd) -> (rc, text)
Difference: the docker transport reports failure the way the original post-check did (eos_json returns None,
eos_text returns a non-zero rc); the eAPI transport raises TransportError subclasses instead of hiding the cause.

Python 3.11+ standard library only. Credentials come from arguments; the CLI reads them from the environment
(EOS_USERNAME / EOS_PASSWORD) or from --credentials-file, never from the repository.

  python3 lab/eos_transport.py --target LEAF1=192.0.2.11 --cmd "show version" --insecure
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class TransportError(Exception):
    """Base class for every transport failure."""


class AuthError(TransportError):
    """HTTP 401: the switch rejected the credentials."""


class CommandError(TransportError):
    """eAPI JSON-RPC error object; carries code, message and the failing command index (None if unknown)."""

    def __init__(self, code: int, message: str, index: int | None = None, command: str | None = None):
        self.code, self.message, self.index, self.command = code, message, index, command
        super().__init__(f"eAPI error {code}: {message} (command index {index}: {command!r})")


class TransportTimeout(TransportError):
    """The switch did not answer within the timeout."""


class ProtocolError(TransportError):
    """The reply was not JSON or not a well-formed JSON-RPC response."""


class UnknownNodeError(TransportError):
    """The node name is not in the transport's targets."""


def raw_name(cmd: str) -> str:
    """'show bfd peers | json' -> 'show_bfd_peers.json'; other commands -> '<words>.txt'."""
    is_json = cmd.rstrip().endswith("| json") or cmd.rstrip().endswith(" json")
    base = re.sub(r"\s*\|\s*json$|\s+json$", "", cmd.strip())
    return re.sub(r"[^A-Za-z0-9.-]+", "_", base).strip("_") + (".json" if is_json else ".txt")


def _loads(text: str):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def parse_ping_summary(text: str) -> tuple[int, int] | None:
    """(sent, received) from iputils ('3 packets transmitted, 3 received') or BusyBox ('3 packets received')."""
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def strip_json_pipe(cmd: str) -> str:
    """'show version | json' -> 'show version' (eAPI takes the format as a parameter)."""
    return re.sub(r"\s*\|\s*json\s*$", "", cmd.strip())


class _RawSaver:
    """Raw output saving shared by both transports: <raw_dir>/<node>/<name> and <raw_dir>/calls.jsonl."""

    def __init__(self, raw_dir: Path | None):
        self.raw_dir = Path(raw_dir) if raw_dir else None
        self._lock = threading.Lock()

    def save_file(self, node: str, name: str, text: str) -> str | None:
        if not self.raw_dir:
            return None
        d = self.raw_dir / node
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
        return f"{node}/{name}"

    def log_call(self, record: dict) -> None:
        if not self.raw_dir:
            return
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.raw_dir / "calls.jsonl", "a") as f:
            f.write(json.dumps(record) + "\n")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProtocolError(f"unexpected HTTP {code} redirect from {req.full_url}")


class EapiTransport(_RawSaver):
    """eAPI: POST <scheme>://<addr>/command-api, JSON-RPC runCmds version 1, cmds ['enable', *cmds]."""

    def __init__(self, targets: dict[str, str], username: str, password: str, *,
                 verify_tls: bool | ssl.SSLContext = True, timeout: float = 30.0, raw_dir: Path | None = None,
                 scheme: str = "https"):
        super().__init__(raw_dir)
        self.targets, self.timeout, self.scheme = dict(targets), timeout, scheme
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self._auth = f"Basic {token}"
        if isinstance(verify_tls, ssl.SSLContext):
            self._ctx = verify_tls
        else:
            self._ctx = ssl.create_default_context()
            if not verify_tls:
                self._ctx.check_hostname = False
                self._ctx.verify_mode = ssl.CERT_NONE
        # No environment proxies, no redirects (a redirect would forward the Authorization header).
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=self._ctx),
            urllib.request.HTTPHandler(), _RefuseRedirect())
        self._next = 0
        self._id_lock = threading.Lock()

    def _next_id(self) -> str:
        with self._id_lock:
            self._next += 1
            return str(self._next)

    def run(self, node: str, cmds: list, fmt: str = "json") -> list:
        """Run cmds on node and return one result per command (the 'enable' result is dropped).

        A command is a string, or a dict {"cmd": str, "input": str} for multi-line input (RCF code blocks)."""
        if node not in self.targets:
            raise UnknownNodeError(f"unknown node {node!r}")
        if fmt not in ("json", "text"):
            raise ValueError(f"fmt must be 'json' or 'text', not {fmt!r}")
        clean = [c if isinstance(c, dict) else strip_json_pipe(c) for c in cmds]
        body = {"jsonrpc": "2.0", "method": "runCmds", "id": self._next_id(),
                "params": {"version": 1, "cmds": ["enable", *clean], "format": fmt}}
        url = f"{self.scheme}://{self.targets[node]}/command-api"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
            "Content-Type": "application/json", "Authorization": self._auth})
        t0 = time.monotonic()
        deadline = t0 + self.timeout
        status, raw, results, err = None, "", None, None
        try:
            try:
                with self._opener.open(req, timeout=self.timeout) as r:
                    status, raw = r.status, self._read_body(node, r, deadline)
            except urllib.error.HTTPError as e:
                status = e.code
                if e.code == 401:
                    raise AuthError(f"{node}: HTTP 401 unauthorized") from None
                raw = self._read_body(node, e, deadline)
                if not (raw.lstrip().startswith("{") and '"error"' in raw):
                    raise TransportError(f"{node}: HTTP {e.code}") from None
            except TransportError:
                raise
            except (TimeoutError, socket.timeout) as e:
                raise TransportTimeout(f"{node}: no answer within {self.timeout}s") from e
            except urllib.error.URLError as e:
                if isinstance(e.reason, (TimeoutError, socket.timeout)):
                    raise TransportTimeout(f"{node}: no answer within {self.timeout}s") from e
                raise TransportError(f"{node}: {e.reason}") from e
            except http.client.HTTPException as e:
                raise ProtocolError(f"{node}: bad HTTP reply ({type(e).__name__})") from e
            except OSError as e:
                raise TransportError(f"{node}: {e}") from e
            if time.monotonic() > deadline:
                raise TransportTimeout(f"{node}: no complete answer within {self.timeout}s")
            results = self._unwrap(node, body["id"], raw, clean)
            return results
        except TransportError as e:
            err = f"{type(e).__name__}: {e}"
            raise
        finally:
            self._record(node, clean, fmt, status, raw, results, err, time.monotonic() - t0)

    def _read_body(self, node: str, resp, deadline: float) -> str:
        """Read the whole body in chunks; the call as a whole (connect + headers + body) is bounded by the deadline."""
        chunks = []
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TransportTimeout(f"{node}: no complete answer within {self.timeout}s")
                try:  # shrink the per-read socket timeout to what is left (best effort)
                    resp.fp.raw._sock.settimeout(left)
                except AttributeError:
                    pass
                chunk = resp.read1(4096)  # returns what has arrived instead of waiting for a full chunk
                if not chunk:
                    break
                chunks.append(chunk)
        except (TimeoutError, socket.timeout) as e:
            raise TransportTimeout(f"{node}: no complete answer within {self.timeout}s") from e
        except http.client.HTTPException as e:
            raise ProtocolError(f"{node}: bad HTTP reply ({type(e).__name__})") from e
        except OSError as e:
            raise TransportError(f"{node}: {e}") from e
        return b"".join(chunks).decode("utf-8", "replace")

    @staticmethod
    def _unwrap(node: str, rid: str, raw: str, cmds: list[str]) -> list:
        try:
            doc = json.loads(raw)
        except ValueError as e:
            raise ProtocolError(f"{node}: reply is not JSON") from e
        if not isinstance(doc, dict):
            raise ProtocolError(f"{node}: reply is not a JSON object")
        if "error" in doc:
            e = doc["error"] if isinstance(doc["error"], dict) else {}
            index = None
            data = e.get("data")
            if isinstance(data, list):
                for i, item in enumerate(data):
                    if isinstance(item, dict) and "errors" in item:
                        index = i - 1  # data[0] is the 'enable' result
                        break
            if index is not None and index < 0:
                index = None
            cmd = cmds[index] if index is not None and index < len(cmds) else None
            raise CommandError(e.get("code", -1), str(e.get("message", "")), index, cmd)
        res = doc.get("result")
        if doc.get("id") != rid or not isinstance(res, list) or len(res) != len(cmds) + 1:
            raise ProtocolError(f"{node}: malformed JSON-RPC reply (id or result mismatch)")
        return res[1:]

    def _record(self, node, cmds, fmt, status, raw, results, err, secs) -> None:
        if not self.raw_dir:
            return
        files = []
        for i, c in enumerate(cmds if results is not None else []):
            c = c["cmd"] if isinstance(c, dict) else c
            name = raw_name(c + " | json") if fmt == "json" else raw_name(c)
            r = results[i]
            text = json.dumps(r, indent=1) if fmt == "json" else str(r.get("output", "") if isinstance(r, dict) else r)
            files.append(self.save_file(node, name, text))
        if results is None and raw:
            files.append(self.save_file(node, "last_error_reply.txt", raw))
        self.log_call({"node": node, "cmds": cmds, "format": fmt, "status": status, "seconds": round(secs, 2),
                       "files": files, "error": err})

    def eos_json(self, node: str, cmd: str):
        return self.run(node, [cmd], "json")[0]

    def eos_text(self, node: str, cmd: str) -> tuple[int, str]:
        res = self.run(node, [cmd], "text")[0]
        return 0, res.get("output", "") if isinstance(res, dict) else str(res)


class DockerExecTransport(_RawSaver):
    """docker exec into containerlab nodes. No sudo. With raw_dir set, every call is saved:
    <raw_dir>/<node>/<command words>.<json|txt> (stdout) and <raw_dir>/calls.jsonl (node, argv, rc, seconds, stderr)."""

    def __init__(self, prefix: str, timeout: int = 120, docker: str = "docker", raw_dir: Path | None = None):
        super().__init__(raw_dir)
        self.prefix, self.timeout, self.docker = prefix, timeout, docker

    def exec(self, node: str, argv: list[str], timeout: int | None = None) -> tuple[int, str, str]:
        t0 = time.monotonic()
        try:
            p = subprocess.run([self.docker, "exec", self.prefix + node, *argv], capture_output=True, text=True,
                               timeout=timeout or self.timeout)
            rc, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            rc, out, err = 124, "", "timeout"
        except FileNotFoundError as e:
            rc, out, err = 127, "", str(e)
        self._save(node, argv, rc, out, err, time.monotonic() - t0)
        return rc, out, err

    def _save(self, node, argv, rc, out, err, secs):
        if not self.raw_dir:
            return
        cmd = argv[-1] if argv[:1] in (["Cli"], ["vtysh"]) else " ".join(argv)
        f = self.save_file(node, raw_name(cmd), out)
        self.log_call({"node": node, "argv": argv, "rc": rc, "seconds": round(secs, 2), "file": f,
                       "stdout_bytes": len(out), "stderr": err[:500]})

    def eos_text(self, node: str, cmd: str) -> tuple[int, str]:
        rc, out, err = self.exec(node, ["Cli", "-p", "15", "-c", cmd])
        return rc, out + err

    def eos_json(self, node: str, cmd: str):
        rc, out, _err = self.exec(node, ["Cli", "-p", "15", "-c", f"{cmd} | json"])
        return _loads(out) if rc == 0 else None

    def frr_text(self, node: str, cmd: str) -> tuple[int, str]:
        rc, out, err = self.exec(node, ["vtysh", "-c", cmd])
        return rc, out + err

    def frr_json(self, node: str, cmd: str):
        rc, out, _err = self.exec(node, ["vtysh", "-c", f"{cmd} json"])
        return _loads(out) if rc == 0 else None

    def ping(self, node: str, target: str, count: int = 3, deadline: int = 5) -> tuple[int, int] | None:
        rc, out, err = self.exec(node, ["ping", "-c", str(count), "-w", str(deadline), target], timeout=deadline + 10)
        return parse_ping_summary(out + err)


class CliTransport(_RawSaver):
    """EOS commands through `docker exec <prefix><node> Cli -p 15 -c ...`, with the eAPI transport's run() contract, so
    a lab script can use either. The lab path: eAPI on Management1 in the management VRF never answered on cEOS 4.36.2F
    (HTTP 000). A show command runs as '<cmd> | json' (or plain for fmt 'text' -> {'output': text}); a list that
    contains 'configure' runs as one Cli session (lines joined by newlines; a {'cmd', 'input'} entry adds its input
    lines). Errors: a '% ...' EOS reply raises CommandError, code 1000 for 'could not run command' / 'BGP inactive'
    (the eAPI code lab scripts retry), 1002 otherwise; rc 124 (docker exec over the timeout) raises TransportTimeout."""

    INACTIVE = re.compile(r"(?i)BGP inactive|could not run command")

    def __init__(self, prefix: str, nodes, timeout: float = 60, raw_dir: Path | None = None, execf=None):
        super().__init__(raw_dir)
        self.prefix, self.nodes, self.timeout = prefix, set(nodes), int(timeout)
        self._exec = execf or self._docker

    def _docker(self, container: str, argv: list[str], timeout: int) -> tuple[int, str, str]:
        try:
            p = subprocess.run(["docker", "exec", container, *argv], capture_output=True, text=True, timeout=timeout)
            return p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            return 124, "", "timeout"

    def _cli(self, node: str, script: str) -> str:
        t0 = time.monotonic()
        rc, out, err = self._exec(self.prefix + node, ["Cli", "-p", "15", "-c", script], self.timeout)
        self.log_call({"node": node, "cli": script[:2000], "rc": rc, "seconds": round(time.monotonic() - t0, 2),
                       "stderr": err[:500]})
        text = out + err
        if rc == 124:
            raise TransportTimeout(f"{node}: docker exec Cli over {self.timeout} s: {script[:80]!r}")
        bad = [ln.strip() for ln in text.splitlines() if ln.lstrip().startswith("% ")]
        if bad:
            code = 1000 if self.INACTIVE.search(" ".join(bad)) else 1002
            raise CommandError(code, "; ".join(bad)[:400], None, script.splitlines()[0][:200])
        if rc != 0:
            raise TransportError(f"{node}: docker exec Cli rc {rc}: {text.strip()[:200]}")
        return out

    def run(self, node: str, cmds: list, fmt: str = "json") -> list:
        if node not in self.nodes:
            raise UnknownNodeError(f"unknown node {node!r}")
        if fmt not in ("json", "text"):
            raise ValueError(f"fmt must be 'json' or 'text', not {fmt!r}")
        if any((c if isinstance(c, str) else c["cmd"]).strip() == "configure" for c in cmds):
            lines = []
            for c in cmds:
                lines += [c] if isinstance(c, str) else [c["cmd"], *c["input"].splitlines()]
            self._cli(node, "\n".join(lines))
            return [{} if fmt == "json" else {"output": ""} for _ in cmds]
        res = []
        for c in cmds:
            cmd = strip_json_pipe(c if isinstance(c, str) else c["cmd"])
            if fmt == "json":
                out = self._cli(node, f"{cmd} | json")
                doc = _loads(out)
                if not isinstance(doc, (dict, list)):
                    raise ProtocolError(f"{node}: '{cmd} | json' reply is not JSON: {out.strip()[:120]!r}")
                if isinstance(doc, dict) and doc.get("errors") and len(doc) == 1:   # Cli '| json' error form
                    msg = "; ".join(map(str, doc["errors"]))[:400]
                    raise CommandError(1000 if self.INACTIVE.search(msg) else 1002, msg, None, cmd)
                self.save_file(node, raw_name(f"{cmd} | json"), out)
                res.append(doc)
            else:
                out = self._cli(node, cmd)
                self.save_file(node, raw_name(cmd), out)
                res.append({"output": out})
        return res

    def eos_json(self, node: str, cmd: str):
        return self.run(node, [cmd], "json")[0]

    def eos_text(self, node: str, cmd: str) -> tuple[int, str]:
        return 0, self.run(node, [cmd], "text")[0]["output"]


def lab_transport(kind: str, targets: dict[str, str], prefix: str, timeout: float, raw_dir: Path | None = None,
                  insecure: bool = False):
    """'docker' (default for the lab: CliTransport over the node names) or 'eapi' (EOS_USERNAME / EOS_PASSWORD)."""
    if kind == "docker":
        return CliTransport(prefix, targets, timeout=timeout, raw_dir=raw_dir)
    if kind == "eapi":
        return EapiTransport(targets, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD"], verify_tls=not insecure,
                             timeout=timeout, raw_dir=raw_dir)
    raise ValueError(f"transport must be docker or eapi, not {kind!r}")


def _credentials(path: str | None) -> tuple[str, str]:
    if path:
        text = Path(path).read_text().strip()
        try:
            doc = json.loads(text)
            return doc["username"], doc["password"]
        except (ValueError, KeyError, TypeError):
            lines = text.splitlines()
            if len(lines) < 2:
                raise SystemExit("credentials file: JSON {username, password} or two lines (user, password)") from None
            return lines[0], lines[1]
    user, pw = os.environ.get("EOS_USERNAME"), os.environ.get("EOS_PASSWORD")
    if not user or pw is None:
        raise SystemExit("set EOS_USERNAME and EOS_PASSWORD or pass --credentials-file")
    return user, pw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run show commands on switches over eAPI and print JSON.")
    ap.add_argument("--target", action="append", required=True, metavar="NAME=ADDR")
    ap.add_argument("--cmd", action="append", required=True)
    ap.add_argument("--format", choices=["json", "text"], default="json")
    ap.add_argument("--insecure", action="store_true", help="do not verify the switch certificate")
    ap.add_argument("--scheme", choices=["https", "http"], default="https")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--credentials-file")
    ap.add_argument("--raw-dir", type=Path)
    ap.add_argument("--parallel", type=int, default=8)
    a = ap.parse_args(argv)
    targets = {}
    for t in a.target:
        name, sep, addr = t.partition("=")
        if not sep or not name or not addr:
            ap.error(f"--target must be NAME=ADDR, got {t!r}")
        targets[name] = addr
    user, pw = _credentials(a.credentials_file)
    tr = EapiTransport(targets, user, pw, verify_tls=not a.insecure, timeout=a.timeout, raw_dir=a.raw_dir,
                       scheme=a.scheme)

    def one(node: str):
        try:
            return node, tr.run(node, a.cmd, a.format)
        except TransportError as e:
            return node, {"error": type(e).__name__, "message": str(e)}

    with ThreadPoolExecutor(max_workers=max(1, a.parallel)) as pool:
        out = dict(pool.map(one, targets))
    print(json.dumps(out, indent=2))
    return 1 if any(isinstance(v, dict) and "error" in v for v in out.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
