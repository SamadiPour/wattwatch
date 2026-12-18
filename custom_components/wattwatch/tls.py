"""A self-signed certificate for the stick-facing TLS listener (the stick never checks it)."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def ensure_cert(directory: Path) -> tuple[str, str]:
    """Return (certfile, keyfile) in directory, creating them on first use. Runs blocking I/O."""
    directory.mkdir(parents=True, exist_ok=True)
    crt, key = directory / "stick.crt", directory / "stick.key"
    if crt.exists() and key.exists():
        return str(crt), str(key)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "wattwatch")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=3650)).sign(private, hashes.SHA256()))
    key.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                          serialization.NoEncryption()))
    os.chmod(key, 0o600)
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(crt), str(key)
