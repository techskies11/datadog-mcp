"""anyio is shared by httpx, mcp, starlette, sse-starlette, and watchfiles.

The lockfile pin is the copy every one of those installs gets.
"""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
import tempfile
import threading
from importlib.metadata import version
from pathlib import Path

import anyio
import pytest
from anyio.streams.tls import TLSStream

REPO_ROOT = Path(__file__).resolve().parents[1]
# 4.14.2 encodes TLS host names with IDNA 2008 and forwards extra_groups.
MINIMUM = (4, 14, 2)
# These two labels differ: IDNA 2003 maps the sharp s to "ss", IDNA 2008 does not.
UNICODE_HOST = "fa\u00df.de"
IDNA_2003_NAME = "fass.de"
IDNA_2008_NAME = "xn--fa-hia.de"
SHARED_CALLERS = (
    "httpx",
    "mcp",
    "py-key-value-aio",
    "sse-starlette",
    "starlette",
    "watchfiles",
)


def _parse_version(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in raw.split("."))


def _locked_anyio_versions() -> list[tuple[int, ...]]:
    lines = (REPO_ROOT / "uv.lock").read_text().splitlines()
    versions: list[tuple[int, ...]] = []
    header = 'name = "anyio"'
    for index, line in enumerate(lines):
        if line != header:
            continue
        version_line = lines[index + 1]
        assert version_line.startswith("version = ")
        raw = version_line.split("=", 1)[1].strip().strip('"')
        versions.append(_parse_version(raw))
    assert versions, "uv.lock must pin anyio"
    return versions


def _caller_anyio_pins() -> dict[str, list[tuple[int, ...]]]:
    pins: dict[str, list[tuple[int, ...]]] = {}
    blocks = (REPO_ROOT / "uv.lock").read_text().split("\n[[package]]\n")
    for block in blocks[1:]:
        name_line = next(line for line in block.splitlines() if line.startswith("name = "))
        name = name_line.split("=", 1)[1].strip().strip('"')
        if name not in SHARED_CALLERS:
            continue
        found: list[tuple[int, ...]] = []
        for line in block.splitlines():
            if 'name = "anyio"' not in line or 'version = "' not in line:
                continue
            raw = line.split('version = "', 1)[1].split('"', 1)[0]
            found.append(_parse_version(raw))
        pins[name] = found
    return pins


def _write_cert(directory: Path, dns_name: str) -> tuple[Path, Path]:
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
            f"/CN={dns_name}",
            "-addext",
            f"subjectAltName=DNS:{dns_name}",
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


async def _handshake(dns_name: str, hostname: str) -> bytes:
    """Wrap a localhost socket and check the certificate against hostname."""
    with tempfile.TemporaryDirectory() as raw_directory:
        directory = Path(raw_directory)
        cert_path, key_path = _write_cert(directory, dns_name)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(cert_path, key_path)
        client_context = ssl.create_default_context()
        client_context.load_verify_locations(cert_path)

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
                tls.send(b"ok")
                tls.close()
            except ssl.SSLError:
                return
            finally:
                connection.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            stream = await anyio.connect_tcp("127.0.0.1", port)
            # standard_compatible=False skips the closing handshake. The payload
            # is enough to prove the certificate check finished.
            wrapped = await TLSStream.wrap(
                stream,
                hostname=hostname,
                ssl_context=client_context,
                standard_compatible=False,
            )
            payload = await wrapped.receive()
            await wrapped.aclose()
            return payload
        finally:
            listener.close()
            thread.join(timeout=2)


def test_locked_anyio_is_at_least_fixed_release() -> None:
    """A pin below 4.14.2 is the vulnerable release and must not be locked."""
    versions = _locked_anyio_versions()
    assert versions
    assert all(pinned >= MINIMUM for pinned in versions)
    installed = _parse_version(version("anyio"))
    assert installed >= MINIMUM
    assert installed in versions


def test_shared_callers_lock_the_fixed_anyio() -> None:
    """httpx, the MCP stack, and watchfiles must not keep a separate older pin."""
    pins = _caller_anyio_pins()
    assert set(pins) == set(SHARED_CALLERS)
    for name, found in pins.items():
        assert found, name
        assert all(pinned >= MINIMUM for pinned in found), name


@pytest.mark.asyncio
async def test_checked_process_still_succeeds() -> None:
    """A normal child process still completes after the anyio upgrade."""
    completed = await anyio.run_process(["/bin/true"])
    assert completed.returncode == 0


@pytest.mark.asyncio
async def test_clearing_supplementary_groups_is_not_swapped_for_the_primary_group() -> None:
    """4.14.0 passed the primary group integer where extra_groups was expected.

    That raised TypeError before the privilege check. 4.14.2 forwards the
    empty list, so an unprivileged caller reaches PermissionError instead.
    """
    if os.name != "posix":
        pytest.skip("supplementary groups are a POSIX check")
    with pytest.raises(PermissionError):
        await anyio.run_process(["/bin/true"], group=os.getgid(), extra_groups=[])


@pytest.mark.asyncio
async def test_idna_2008_certificate_still_verifies() -> None:
    """A certificate for the IDNA 2008 name of the host still completes TLS."""
    payload = await _handshake(IDNA_2008_NAME, UNICODE_HOST)
    assert payload == b"ok"


@pytest.mark.asyncio
async def test_ascii_certificate_still_verifies() -> None:
    """An ordinary ASCII host name still completes TLS."""
    payload = await _handshake("localhost", "localhost")
    assert payload == b"ok"


@pytest.mark.asyncio
async def test_idna_2003_certificate_is_rejected() -> None:
    """A certificate for the IDNA 2003 spelling of the same host is rejected."""
    with pytest.raises(ssl.SSLCertVerificationError):
        await _handshake(IDNA_2003_NAME, UNICODE_HOST)
