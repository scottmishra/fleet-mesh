"""The hub's own self-signed TLS certificate.

Created once in the data directory. Agents do not use a CA: they pin this
certificate's SHA-256 fingerprint at enrolment (same scheme as fleet-secrets),
so the names on it are informational.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
from pathlib import Path

NAMES = [n.strip() for n in os.environ.get(
    "FLEETMESH_TLS_NAMES", "127.0.0.1,localhost").split(",") if n.strip()]


def fingerprint(cert_pem: bytes) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    cert = x509.load_pem_x509_certificate(cert_pem)
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def ensure_cert(data_dir: Path):
    """Return (certfile, keyfile, sha256 fingerprint), creating them if missing."""
    certfile, keyfile = data_dir / "tls.crt", data_dir / "tls.key"
    if not (certfile.exists() and keyfile.exists()):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fleet-mesh hub")])
        alt = []
        for n in NAMES:
            try:
                alt.append(x509.IPAddress(ipaddress.ip_address(n)))
            except ValueError:
                alt.append(x509.DNSName(n))
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder()
                .subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=3650))
                .add_extension(x509.SubjectAlternativeName(alt), critical=False)
                .sign(key, hashes.SHA256()))
        data_dir.mkdir(parents=True, exist_ok=True)
        keyfile.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        os.chmod(keyfile, 0o600)
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    fp = fingerprint(certfile.read_bytes())
    (data_dir / "tls.fingerprint").write_text(fp + "\n")
    return certfile, keyfile, fp
