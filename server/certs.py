"""Make TLS certificates for the Node API (port 8332). No internet needed.

We are our own Certificate Authority (CA). The CA signs:
  - the server's certificate (proves "this really is the ClassCoin node")
  - client certificates (for mtls: proves "this really is the bank")

Run on the ClassCoin server, as the user that owns /opt/classcoin/data:
  python3 server/certs.py ca                         # once
  python3 server/certs.py server --ip 192.168.50.100   # the node's own cert
  python3 server/certs.py client rosenbank           # one per client (for mtls)

Copy ca.crt to every client so it can check the server.
For mtls, also copy client-NAME.crt and client-NAME.key to that client.
Keys (*.key) are secret. They live in data/, which git ignores.
"""
from __future__ import annotations

import argparse
import datetime
import ipaddress
import os
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DEFAULT_DIR = Path("/opt/classcoin/data/tls")
CA_DAYS = 3650
CERT_DAYS = 825          # browsers and tools dislike longer server certs
CA_NAME = "ClassCoin Classroom CA"

CA_CERT = "ca.crt"
CA_KEY = "ca.key"
SERVER_CERT = "node-api.crt"
SERVER_KEY = "node-api.key"


class CertError(ValueError):
    """Something is missing or wrong with the certificate files."""


# ---------- Small helpers ----------

def new_key() -> ec.EllipticCurvePrivateKey:
    """A new ECDSA P-256 key. Every TLS library supports it."""
    return ec.generate_private_key(ec.SECP256R1())


def write_key(path: Path, key: ec.EllipticCurvePrivateKey) -> None:
    """Save a private key so only its owner can read it (mode 600)."""
    data = key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
    if path.exists():
        path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def write_cert(path: Path, cert: x509.Certificate) -> None:
    """Save a certificate. Certificates are public."""
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def load_ca(folder: Path) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    """Read the CA certificate and key."""
    cert_path = folder / CA_CERT
    key_path = folder / CA_KEY
    if not cert_path.exists() or not key_path.exists():
        raise CertError(f"no CA in {folder}. Run: python3 server/certs.py ca")
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise CertError("ca.key is not an ECDSA key")
    return cert, key


def name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


# ---------- Making certificates ----------

def make_ca(folder: Path) -> Path:
    """Make the classroom CA. Every other cert is signed by it."""
    folder.mkdir(parents=True, exist_ok=True)
    key = new_key()
    start = now() - datetime.timedelta(minutes=5)   # small allowance for clock drift
    cert = (
        x509.CertificateBuilder()
        .subject_name(name(CA_NAME))
        .issuer_name(name(CA_NAME))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + datetime.timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                     content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        # Key IDs: newer Python (3.13+) refuses certs without them.
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    write_key(folder / CA_KEY, key)
    write_cert(folder / CA_CERT, cert)
    return folder / CA_CERT


def _signed_cert(folder: Path, common_name: str, usage: x509.ObjectIdentifier,
                 alt_names: list[x509.GeneralName]) -> tuple[x509.Certificate,
                                                             ec.EllipticCurvePrivateKey]:
    """A cert for a server or a client, signed by our CA."""
    ca_cert, ca_key = load_ca(folder)
    key = new_key()
    start = now() - datetime.timedelta(minutes=5)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name(common_name))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + datetime.timedelta(days=CERT_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=False, crl_sign=False,
                                     content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=True,
                                     encipher_only=False, decipher_only=False), critical=True)
        # Key IDs: newer Python (3.13+) refuses certs without them.
        # The CA's ID is worked out from its public key, so this also works
        # with a CA made before this change.
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                       critical=False)
    )
    if alt_names:
        builder = builder.add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
    return builder.sign(ca_key, hashes.SHA256()), key


def make_server_cert(folder: Path, ips: list[str], dns_names: list[str]) -> Path:
    """The Node API's own cert. Clients check the IP or name they connect to is in it."""
    alt_names: list[x509.GeneralName] = []
    for text in ips:
        alt_names.append(x509.IPAddress(ipaddress.ip_address(text)))
    for text in dns_names:
        alt_names.append(x509.DNSName(text))
    if not alt_names:
        raise CertError("give at least one --ip or --dns for the server cert")
    cert, key = _signed_cert(folder, "ClassCoin Node API", ExtendedKeyUsageOID.SERVER_AUTH,
                             alt_names)
    write_key(folder / SERVER_KEY, key)
    write_cert(folder / SERVER_CERT, cert)
    return folder / SERVER_CERT


def make_client_cert(folder: Path, client_name: str) -> Path:
    """A client cert (for mtls), like one for the bank."""
    if not client_name.replace("-", "").isalnum():
        raise CertError("client name: letters, digits and dashes only")
    cert, key = _signed_cert(folder, client_name, ExtendedKeyUsageOID.CLIENT_AUTH, [])
    write_key(folder / f"client-{client_name}.key", key)
    write_cert(folder / f"client-{client_name}.crt", cert)
    return folder / f"client-{client_name}.crt"


# ---------- Command line ----------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TLS certificates for the Node API")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="where cert files live")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ca", help="make the classroom CA (once)")
    server = sub.add_parser("server", help="make the Node API server cert")
    server.add_argument("--ip", action="append", default=[], help="server IP (repeat for more)")
    server.add_argument("--dns", action="append", default=[], help="server name (repeat)")
    client = sub.add_parser("client", help="make a client cert for mtls")
    client.add_argument("name", help="client name, like rosenbank")
    args = parser.parse_args(argv)
    folder = Path(args.dir)
    try:
        if args.command == "ca":
            if (folder / CA_KEY).exists():
                print(f"A CA already exists in {folder}. Delete it first to make a new one.")
                return 1
            print("Made", make_ca(folder))
        elif args.command == "server":
            print("Made", make_server_cert(folder, args.ip, args.dns))
        else:
            print("Made", make_client_cert(folder, args.name))
    except (CertError, ValueError) as err:
        print("Error:", err)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
