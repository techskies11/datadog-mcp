"""PyJWT is the MCP SDK's JWT library. The lockfile pin is the copy every install gets."""

from __future__ import annotations

import base64
from importlib.metadata import version
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from jwt import PyJWK
from jwt.exceptions import InvalidKeyError
from mcp.client.auth.extensions.client_credentials import JWTParameters, SignedJWTParameters

REPO_ROOT = Path(__file__).resolve().parents[1]
# 2.14.0 closes the seven advisories named on the ticket. 2.15.0 is the first
# release that also closes the later alerts Dependabot still opens on 2.14.0.
MINIMUM = (2, 15, 0)
AUDIENCE = "https://auth.example.test"
HMAC_SECRET = b"test-hmac-key-32-bytes-long!!!!"


def _parse_version(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in raw.split("."))


def _locked_pyjwt_version() -> tuple[int, ...]:
    lines = (REPO_ROOT / "uv.lock").read_text().splitlines()
    header = 'name = "pyjwt"'
    matches = [index for index, line in enumerate(lines) if line == header]
    assert len(matches) == 1, "uv.lock must pin one PyJWT release"
    version_line = lines[matches[0] + 1]
    assert version_line.startswith("version = ")
    raw = version_line.split("=", 1)[1].strip().strip('"')
    return _parse_version(raw)


def _signing_key() -> tuple[RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return key, pem


def test_locked_pyjwt_is_at_least_fixed_release() -> None:
    """A pin below 2.15.0 leaves a Dependabot alert open and must not be locked."""
    locked = _locked_pyjwt_version()
    assert locked >= MINIMUM
    installed = _parse_version(version("pyjwt"))
    assert installed >= MINIMUM
    assert installed == locked


def test_mcp_depends_on_the_shared_pyjwt_pin() -> None:
    """The MCP client assertion signer must not keep a separate older pin."""
    blocks = (REPO_ROOT / "uv.lock").read_text().split("\n[[package]]\n")
    mcp_block = next(
        block for block in blocks[1:] if any(line == 'name = "mcp"' for line in block.splitlines())
    )
    assert 'name = "pyjwt"' in mcp_block
    for line in mcp_block.splitlines():
        if 'name = "pyjwt"' not in line or 'version = "' not in line:
            continue
        raw = line.split('version = "', 1)[1].split('"', 1)[0]
        assert _parse_version(raw) >= MINIMUM


@pytest.mark.asyncio
async def test_mcp_client_assertion_still_verifies() -> None:
    """SignedJWTParameters still produces a client assertion the public key accepts."""
    private_key, pem = _signing_key()
    provider = SignedJWTParameters(
        issuer="mcp-client",
        subject="mcp-client",
        signing_key=pem,
    ).create_assertion_provider()
    token = await provider(AUDIENCE)
    claims = jwt.decode(
        token,
        private_key.public_key(),
        algorithms=["RS256"],
        audience=AUDIENCE,
    )
    assert claims["iss"] == "mcp-client"
    assert claims["sub"] == "mcp-client"


def test_rfc7523_assertion_still_verifies() -> None:
    """JWTParameters.to_assertion, the other jwt.encode caller, still verifies."""
    private_key, pem = _signing_key()
    token = JWTParameters(
        issuer="mcp-client",
        subject="mcp-client",
        audience=AUDIENCE,
        jwt_signing_key=pem,
        jwt_signing_algorithm="RS256",
    ).to_assertion()
    claims = jwt.decode(
        token,
        private_key.public_key(),
        algorithms=["RS256"],
        audience=AUDIENCE,
    )
    assert claims["sub"] == "mcp-client"


def test_nonempty_oct_jwk_still_loads() -> None:
    """A normal oct JWK still becomes an HMAC key."""
    encoded = base64.urlsafe_b64encode(HMAC_SECRET).rstrip(b"=").decode("ascii")
    key = PyJWK({"kty": "oct", "k": encoded})
    assert key.key == HMAC_SECRET


def test_empty_oct_jwk_is_rejected() -> None:
    """An oct JWK with an empty key is the vulnerable verifier input."""
    with pytest.raises(InvalidKeyError):
        PyJWK({"kty": "oct", "k": ""})
