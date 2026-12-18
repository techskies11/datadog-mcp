"""certifi is the CA bundle for datadog-api-client, httpx, and httpcore.

The lockfile pin is the bundle every one of those clients uses.
"""

from __future__ import annotations

import socket
import ssl
import subprocess
import tempfile
import threading
from importlib.metadata import version
from pathlib import Path

import certifi
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
# 2026.10.18 drops the emSign root whose intermediates were revoked.
MINIMUM = (2026, 10, 18)
COMPROMISED_ROOT = "emSign ECC Root CA - G3"
KEPT_ROOT = "ISRG Root X1"
SHARED_CALLERS = ("datadog-api-client", "httpcore", "httpx")


def _parse_version(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in raw.split("."))


def _locked_certifi_version() -> tuple[int, ...]:
    lines = (REPO_ROOT / "uv.lock").read_text().splitlines()
    header = 'name = "certifi"'
    matches = [index for index, line in enumerate(lines) if line == header]
    assert len(matches) == 1, "every client must share one certifi pin"
    version_line = lines[matches[0] + 1]
    assert version_line.startswith("version = ")
    raw = version_line.split("=", 1)[1].strip().strip('"')
    return _parse_version(raw)


def _caller_depends_on_certifi() -> dict[str, list[tuple[int, ...] | None]]:
    pins: dict[str, list[tuple[int, ...] | None]] = {}
    blocks = (REPO_ROOT / "uv.lock").read_text().split("\n[[package]]\n")
    for block in blocks[1:]:
        name_line = next(line for line in block.splitlines() if line.startswith("name = "))
        name = name_line.split("=", 1)[1].strip().strip('"')
        if name not in SHARED_CALLERS:
            continue
        found: list[tuple[int, ...] | None] = []
        for line in block.splitlines():
            stripped = line.strip()
            if not stripped.startswith("{") or 'name = "certifi"' not in stripped:
                continue
            if 'version = "' in stripped:
                raw = stripped.split('version = "', 1)[1].split('"', 1)[0]
                found.append(_parse_version(raw))
            else:
                found.append(None)
        pins[name] = found
    return pins


def _bundle_context() -> ssl.SSLContext:
    """TLS 1.2+ against the locked certifi bundle. CodeQL flags a bare default context."""
    context = ssl.create_default_context(cafile=certifi.where())
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _common_names() -> set[str]:
    context = _bundle_context()
    names: set[str] = set()
    for certificate in context.get_ca_certs():
        subject = certificate.get("subject", ())
        for rdn in subject:
            for key, value in rdn:
                if key == "commonName":
                    names.add(value)
    return names


def _pem_for_subject(common_name: str) -> str:
    marker = f"Subject: CN={common_name} "
    blocks = Path(certifi.where()).read_text().split("-----END CERTIFICATE-----")
    matches = [
        block for block in blocks if marker in block and "-----BEGIN CERTIFICATE-----" in block
    ]
    assert len(matches) == 1, common_name
    body = matches[0].split("-----BEGIN CERTIFICATE-----", 1)[1]
    return "-----BEGIN CERTIFICATE-----" + body + "-----END CERTIFICATE-----\n"


def _write_local_cert(directory: Path) -> tuple[Path, Path]:
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


def test_locked_certifi_is_at_least_fixed_release() -> None:
    """A pin below 2026.10.18 is the vulnerable bundle and must not be locked."""
    locked = _locked_certifi_version()
    assert locked >= MINIMUM
    installed = _parse_version(version("certifi"))
    assert installed >= MINIMUM
    assert installed == locked


def test_shared_callers_use_the_locked_certifi() -> None:
    """The Datadog client and both HTTP stacks must not keep a separate older pin."""
    pins = _caller_depends_on_certifi()
    assert set(pins) == set(SHARED_CALLERS)
    for name, found in pins.items():
        assert found, name
        for pinned in found:
            assert pinned is None or pinned >= MINIMUM, name


def test_kept_public_root_still_verifies() -> None:
    """A root that remains in the bundle still verifies against that bundle."""
    assert KEPT_ROOT in _common_names()
    with tempfile.TemporaryDirectory() as raw_directory:
        certificate = Path(raw_directory) / "root.pem"
        certificate.write_text(_pem_for_subject(KEPT_ROOT))
        verified = subprocess.run(
            ["openssl", "verify", "-CAfile", certifi.where(), str(certificate)],
            check=False,
            capture_output=True,
            text=True,
        )
    assert verified.returncode == 0
    assert verified.stdout.strip().endswith(": OK")


def test_compromised_emsign_root_is_absent() -> None:
    """The emSign root with the revoked intermediates is not in the trust store."""
    assert COMPROMISED_ROOT not in _common_names()


def test_certificate_outside_the_bundle_is_rejected() -> None:
    """A certificate that does not chain to the bundle fails verification."""
    with tempfile.TemporaryDirectory() as raw_directory:
        cert_path, key_path = _write_local_cert(Path(raw_directory))
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.minimum_version = ssl.TLSVersion.TLSv1_2
        server_context.load_cert_chain(cert_path, key_path)
        client_context = _bundle_context()

        listener = socket.socket()
        listener.settimeout(5)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def serve() -> None:
            try:
                connection, _address = listener.accept()
            except OSError:
                return
            connection.settimeout(5)
            try:
                tls = server_context.wrap_socket(connection, server_side=True)
                tls.close()
            except ssl.SSLError:
                return
            finally:
                connection.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            client = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                with pytest.raises(ssl.SSLCertVerificationError):
                    client_context.wrap_socket(client, server_hostname="localhost")
            finally:
                client.close()
        finally:
            listener.close()
            thread.join(timeout=2)
