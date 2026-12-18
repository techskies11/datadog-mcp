"""Authlib is a FastMCP extra, so the lockfile pin is the version every install gets."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from authlib.jose.rfc7519.jwt import JsonWebToken


def _jwt() -> JsonWebToken:
    """Import the JOSE API the advisories patch. It stays compatible until 2.0."""
    # authlib.deprecate forces this warning to "always". Ignore it after that
    # module loads and before jose imports, so the assertion stays the signal.
    import authlib.deprecate as deprecate

    warnings.simplefilter("ignore", deprecate.AuthlibDeprecationWarning)
    from authlib.jose import jwt

    return jwt


REPO_ROOT = Path(__file__).resolve().parents[1]
# 1.9.1 rejects an empty HMAC secret. Later 1.9 patches stay above this floor.
MINIMUM = (1, 9, 1)


def _locked_authlib_version() -> tuple[int, ...]:
    lines = (REPO_ROOT / "uv.lock").read_text().splitlines()
    header = 'name = "authlib"'
    matches = [index for index, line in enumerate(lines) if line == header]
    assert len(matches) == 1, "client and server extras must share one Authlib pin"
    version_line = lines[matches[0] + 1]
    assert version_line.startswith("version = ")
    raw = version_line.split("=", 1)[1].strip().strip('"')
    return tuple(int(part) for part in raw.split("."))


def test_locked_authlib_is_at_least_fixed_release() -> None:
    """A pin below 1.9.1 is the vulnerable release and must not be locked."""
    assert _locked_authlib_version() >= MINIMUM


def test_hmac_token_round_trip_still_verifies() -> None:
    """A normal HMAC token still verifies after the Authlib upgrade."""
    jwt = _jwt()
    token = jwt.encode({"alg": "HS256"}, {"sub": "mcp-client"}, "test-hmac-key")
    claims = jwt.decode(token, "test-hmac-key")
    claims.validate()
    assert claims["sub"] == "mcp-client"


def test_empty_hmac_key_is_rejected() -> None:
    """Authlib 1.9.1 rejects an empty HMAC secret instead of signing with it."""
    with pytest.raises(ValueError):
        _jwt().encode({"alg": "HS256"}, {"sub": "mcp-client"}, "")
