#!/usr/bin/env python3
"""Lab eAPI certificates: one throwaway CA per lab run and a certificate and key per cEOS node.

Every rendered config has an SSL profile that names a certificate and key file. EOS stops serving eAPI when the
profile names files that are not there, so each lab node gets its pair before its first boot.

  python3 lab/security/eapi_tls.py --out DIR --cert-name eapi.crt --key-name eapi.key --days 30 \
      --node DC1-POD01-L1=172.20.20.11 --node ...

The file names come from FabricDesign (eapi_certificate, eapi_certificate_key); the caller passes them in.
Writes DIR/ca.pem (give it to eAPI clients as the CA to verify against) and, per node,
DIR/<node>/certs/<cert-name> and DIR/<node>/keys/<key-name> (mode 0600). The CA key is kept in memory only.
On the node the files go to CERT_DIR and KEY_DIR, the directories behind certificate: and sslkey:
(bind-mount the two node directories there, or docker cp the files in after create and before start).
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CERT_DIR = "/persist/secure/ssl/certs"   # behind certificate: on EOS
KEY_DIR = "/persist/secure/ssl/keys"     # behind sslkey: on EOS
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _pem_key(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption()).decode()


def make_ca(days: int, now: datetime | None = None):
    """(CA certificate, CA private key) for one lab run."""
    now = now or datetime.now(UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "lab eAPI test CA")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return cert, key


def node_pair(ca_cert, ca_key, node: str, address: str, days: int, now: datetime | None = None) -> tuple[str, str]:
    """(certificate PEM, key PEM) for a node; the SAN holds its management address and its name."""
    now = now or datetime.now(UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    san = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address)), x509.DNSName(node.lower())])
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node)]))
            .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(san, critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode(), _pem_key(key)


def write_lab(out: Path, nodes: dict[str, str], cert_name: str, key_name: str, days: int) -> dict[str, list[str]]:
    """Write the CA and every node's pair under out; returns {node: [bind for certs, bind for keys]}."""
    for label, v in (("certificate name", cert_name), ("key name", key_name), *(("node", n) for n in nodes)):
        if not _NAME_RE.fullmatch(v or ""):
            raise ValueError(f"bad {label} {v!r}")
    if not isinstance(days, int) or days < 1:
        raise ValueError(f"bad days {days!r}")
    ca_cert, ca_key = make_ca(days)
    out.mkdir(parents=True, exist_ok=True)
    (out / "ca.pem").write_text(ca_cert.public_bytes(serialization.Encoding.PEM).decode())
    binds = {}
    for node, address in sorted(nodes.items()):
        cert, key = node_pair(ca_cert, ca_key, node, address, days)
        (out / node / "certs").mkdir(parents=True, exist_ok=True)
        (out / node / "keys").mkdir(parents=True, exist_ok=True)
        (out / node / "certs" / cert_name).write_text(cert)
        kf = out / node / "keys" / key_name
        kf.write_text("")
        os.chmod(kf, 0o600)
        kf.write_text(key)
        binds[node] = [f"{(out / node / 'certs').resolve()}:{CERT_DIR}", f"{(out / node / 'keys').resolve()}:{KEY_DIR}"]
    return binds


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--cert-name", required=True)
    ap.add_argument("--key-name", required=True)
    ap.add_argument("--days", type=int, required=True)
    ap.add_argument("--node", action="append", required=True, metavar="NAME=ADDRESS")
    a = ap.parse_args(argv)
    try:
        nodes = dict(n.split("=", 1) for n in a.node)
        binds = write_lab(a.out, nodes, a.cert_name, a.key_name, a.days)
    except ValueError as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 2
    for node, b in binds.items():
        print(node, *b)
    return 0


if __name__ == "__main__":
    sys.exit(main())
