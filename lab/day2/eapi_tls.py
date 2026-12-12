"""eAPI TLS certificate checks and file naming for the Day-2 push.

An SSL profile that names a missing or broken certificate stops eAPI on EOS (seen on cEOS 4.36.2F: the profile goes
invalid and HTTPS stops answering). So the push never overwrites the files the live profile uses:

- the certificate and key from the vault are checked first (key matches certificate, valid now and for at least the
  design's minimum number of days, subject alternative name covers the switch's management address or name);
- the file names are the ones in the config, which come from Infrahub; a file already on the switch is never
  overwritten (its certificate must be the vault's, else the push is refused), so a rotation means new names in
  Infrahub: the profile switch to them is then under the commit timer, and the old files stay for the rollback.

The file names are FabricDesign values, so they are the same on every switch and a rotation is fabric-wide: new
names in Infrahub, a new pair per switch in the vault, then a push of every switch. The cost is that one switch cannot
rotate alone. The gain is that every path that renders a config (push, drift report, Ansible, a manual load) names the
same files with no per-switch state, and a half-done rotation shows up as a drift diff.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtensionOID


class TlsCheckError(Exception):
    """The certificate or key cannot be used. Messages never carry key material."""


def fingerprint(cert_pem: str) -> str:
    """SHA-256 over the DER of the first certificate in the PEM, lower-case hex."""
    der = x509.load_pem_x509_certificate(cert_pem.encode()).public_bytes(serialization.Encoding.DER)
    return hashlib.sha256(der).hexdigest()


def pem_certificates(text: str) -> list[str]:
    """The PEM certificate blocks in a text (a file listing, a vault field), in order."""
    return re.findall(r"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+?-----END CERTIFICATE-----", text)


def public_key_matches(cert_pem: str, key_pem: str) -> bool:
    """True when the private key's public half is the certificate's public key."""
    pub = serialization.PublicFormat.SubjectPublicKeyInfo
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode())
        key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    except (ValueError, TypeError):
        return False
    return key.public_key().public_bytes(serialization.Encoding.DER, pub) == \
        cert.public_key().public_bytes(serialization.Encoding.DER, pub)


def _covers(cert: x509.Certificate, names: list[str]) -> bool:
    try:
        san = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    except x509.ExtensionNotFound:
        return False
    ips = {str(i) for i in san.get_values_for_type(x509.IPAddress)}
    dns = [d.lower() for d in san.get_values_for_type(x509.DNSName)]
    for n in names:
        try:
            if str(ipaddress.ip_address(n)) in ips:
                return True
            continue
        except ValueError:
            pass
        n = n.lower()
        for d in dns:
            if d == n or (d.startswith("*.") and "." in n and n.split(".", 1)[1] == d[2:]):
                return True
    return False


def check_pair(cert_pem: str, key_pem: str, *, names: list[str], min_valid_days: int,
               now: datetime | None = None) -> list[str]:
    """Problems with the pair, [] when it can be used. names: the switch's management address and/or name."""
    if not isinstance(min_valid_days, int) or isinstance(min_valid_days, bool) or min_valid_days < 1:
        raise TlsCheckError(f"bad minimum validity {min_valid_days!r} (want a positive number of days)")
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode())
    except ValueError:
        return ["certificate does not parse"]
    try:
        key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    except (ValueError, TypeError):
        return ["key does not parse (or is encrypted)"]
    out = []
    pub = serialization.PublicFormat.SubjectPublicKeyInfo
    if key.public_key().public_bytes(serialization.Encoding.DER, pub) != \
            cert.public_key().public_bytes(serialization.Encoding.DER, pub):
        out.append("key does not match the certificate")
    now = now or datetime.now(UTC)
    if cert.not_valid_before_utc > now:
        out.append(f"certificate not valid before {cert.not_valid_before_utc:%Y-%m-%d %H:%M} UTC")
    if cert.not_valid_after_utc < now + timedelta(days=min_valid_days):
        out.append(f"certificate expires {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC, "
                   f"less than {min_valid_days} days from now")
    if not _covers(cert, [n for n in names if n]):
        out.append(f"certificate subject alternative names cover none of {sorted(n for n in names if n)}")
    return out


def files_on_switch(dir_output: str) -> set[str]:
    """File names in the text of `dir certificate:` or `dir sslkey:` (last field of each listing line)."""
    out = set()
    for ln in dir_output.splitlines():
        parts = ln.split()
        if len(parts) >= 2 and not ln.lstrip().startswith(("Directory of", "No files")) and \
                not re.match(r"^\d+ bytes", ln.strip()):
            out.add(parts[-1])
    return out
