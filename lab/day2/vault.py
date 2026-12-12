"""OpenBao/Vault KV v2 client for the Day-2 push: builds the EOS lines that replace the AAA secrets marker.

The rendered configs carry one line, MARKER, where the secrets belong (TACACS+ key and the break-glass local user).
The push replaces it with lines built from secrets read here. Secrets are held in memory only: never logged, never
in an exception message, never written to disk. The break-glass password is never handled in plaintext, only its
sha512 crypt hash. Transport hardening matches lab/eos_transport.py: stdlib urllib, no proxies, no redirects.

Vault layout (KV v2, mount given by the caller):
  <prefix>/<site>/tacacs                 field: key                (TACACS+ shared key)
  <prefix>/<site>/<device>/breakglass    fields: username, sha512  (sha512 crypt hash, "$6$...")
  <prefix>/<site>/<device>/eapi_tls      fields: certificate, key  (PEM; the eAPI TLS certificate and its key)

The eAPI certificate and key are files on the switch, not config lines. The rendered config names them in its
`management security` SSL profile; the push copies them onto the switch (certificate: and sslkey:) before it loads
that config, so the profile never points at a missing file.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import urllib.error
import urllib.request

MARKER = "__VAULT_INCLUDE_AAA_SECRETS__"
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_SHA512_RE = re.compile(r"\$6\$[A-Za-z0-9./]{1,16}\$[A-Za-z0-9./]{86}")
_CERT_RE = re.compile(r"(-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n?)+")
_PKEY_RE = re.compile(r"-----BEGIN ((RSA|EC) )?PRIVATE KEY-----\n[A-Za-z0-9+/=\n]+"
                      r"-----END ((RSA|EC) )?PRIVATE KEY-----\n?")
_TLS_LINE_RE = re.compile(r"^ +certificate (\S+) key (\S+)\s*$")
_KEY_RE = re.compile(r"[A-Za-z0-9._~+=-]{8,128}")  # no "|" (EOS pipe), quote, space or newline


class VaultError(Exception):
    """Any vault failure. Messages carry the secret path and a reason, never a secret or a response body."""


class MarkerError(VaultError):
    """The config has zero or several markers, or the marker is not alone on its line."""


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise VaultError(f"unexpected HTTP {code} redirect")


class VaultClient:
    def __init__(self, addr: str, token_env: str, mount: str, prefix: str, *,
                 verify_tls: bool | ssl.SSLContext = True, timeout: float, environ=None):
        if not addr.startswith(("http://", "https://")):
            raise VaultError("vault address must start with http:// or https://")
        if addr.startswith("http://") and verify_tls is True:
            raise VaultError("plain http vault address needs verify_tls=False (the explicit insecure flag)")
        for label, v in (("mount", mount), ("prefix", prefix)):
            if not v or not all(_NAME_RE.fullmatch(p) for p in v.split("/")):
                raise VaultError(f"bad vault {label}")
        token = (os.environ if environ is None else environ).get(token_env, "")
        if not token or not token.isprintable() or " " in token:
            raise VaultError(f"environment variable {token_env} is empty or missing")
        self._token, self._addr = token, addr.rstrip("/")
        self._mount, self._prefix, self._timeout = mount, prefix, timeout
        if isinstance(verify_tls, ssl.SSLContext):
            ctx = verify_tls
        else:
            ctx = ssl.create_default_context()
            if not verify_tls:
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx),
            urllib.request.HTTPHandler(), _RefuseRedirect())

    def __repr__(self) -> str:  # never show the token
        return f"VaultClient({self._addr!r}, mount={self._mount!r})"

    def read(self, path: str) -> dict:
        """Data of a KV v2 secret. Errors name the path and the HTTP status only."""
        url = f"{self._addr}/v1/{self._mount}/data/{self._prefix}/{path}"
        req = urllib.request.Request(url, headers={"X-Vault-Token": self._token}, method="GET")
        where = f"{self._mount}/{self._prefix}/{path}"
        try:
            with self._opener.open(req, timeout=self._timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise VaultError(f"vault read {where}: HTTP {e.code}") from None
        except VaultError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise VaultError(f"vault read {where}: {type(e).__name__}") from None
        try:
            data = json.loads(body)["data"]["data"]
        except (ValueError, KeyError, TypeError):
            raise VaultError(f"vault read {where}: reply is not a KV v2 secret") from None
        if not isinstance(data, dict):
            raise VaultError(f"vault read {where}: reply is not a KV v2 secret")
        return data

    def _field(self, path: str, field: str, rx: re.Pattern) -> str:
        v = self.read(path).get(field)
        if not isinstance(v, str) or not rx.fullmatch(v):
            raise VaultError(f"vault secret {self._mount}/{self._prefix}/{path}: field {field!r} missing or malformed")
        return v

    def aaa_lines(self, site: str, device: str) -> list[str]:
        """EOS lines for the marker: TACACS+ key and the break-glass local user (sha512 hash)."""
        for label, v in (("site", site), ("device", device)):
            if not _NAME_RE.fullmatch(v or ""):
                raise VaultError(f"bad {label} name")
        key = self._field(f"{site}/tacacs", "key", _KEY_RE)
        user_path = f"{site}/{device}/breakglass"
        user = self._field(user_path, "username", _USER_RE)
        digest = self._field(user_path, "sha512", _SHA512_RE)
        return [f"tacacs-server key 0 {key}",
                f"username {user} privilege 15 role network-admin secret sha512 {digest}"]

    def eapi_tls(self, site: str, device: str) -> tuple[str, str]:
        """(certificate PEM, key PEM) for the switch's eAPI SSL profile."""
        for label, v in (("site", site), ("device", device)):
            if not _NAME_RE.fullmatch(v or ""):
                raise VaultError(f"bad {label} name")
        path = f"{site}/{device}/eapi_tls"
        return self._field(path, "certificate", _CERT_RE), self._field(path, "key", _PKEY_RE)


def eapi_tls_files(config_text: str) -> tuple[str, str] | None:
    """(certificate file, key file) named by the config's `management security` SSL profile, or None."""
    inside = False
    for ln in config_text.split("\n"):
        if not ln.startswith(" "):
            inside = ln.strip() == "management security"
            continue
        m = _TLS_LINE_RE.match(ln) if inside else None
        if m:
            if not all(_NAME_RE.fullmatch(f) for f in m.groups()):
                raise VaultError("bad certificate or key file name in the SSL profile")
            return m[1], m[2]
    return None


def tls_delivery_commands(cert_name: str, key_name: str, cert_pem: str, key_pem: str) -> list[dict]:
    """eAPI commands that write the certificate and key files the SSL profile names. Each is one command with the
    PEM text as its input, the same as pasting into `copy terminal:` on the CLI."""
    if not (_NAME_RE.fullmatch(cert_name or "") and _NAME_RE.fullmatch(key_name or "")):
        raise VaultError("bad certificate or key file name")
    if not isinstance(cert_pem, str) or not _CERT_RE.fullmatch(cert_pem):
        raise VaultError("certificate is not PEM")
    if not isinstance(key_pem, str) or not _PKEY_RE.fullmatch(key_pem):
        raise VaultError("key is not a PEM private key")
    return [{"cmd": f"copy terminal: certificate:{cert_name}", "input": cert_pem},
            {"cmd": f"copy terminal: sslkey:{key_name}", "input": key_pem}]


def has_marker(config_text: str) -> bool:
    return MARKER in config_text


def substitute(config_text: str, lines: list[str]) -> str:
    """Replace the marker line with lines. Exactly one marker, alone on its line, or MarkerError."""
    n = config_text.count(MARKER)
    if n != 1:
        raise MarkerError(f"want exactly 1 {MARKER} marker, found {n}")
    if not lines or any((not isinstance(ln, str)) or "\n" in ln or "\r" in ln or MARKER in ln for ln in lines):
        raise MarkerError("replacement must be a non-empty list of single lines")
    out, hit = [], False
    for ln in config_text.split("\n"):
        if ln.strip() == MARKER:
            out.extend(lines)
            hit = True
        else:
            out.append(ln)
    if not hit:
        raise MarkerError(f"{MARKER} must stand alone on its line")
    return "\n".join(out)
