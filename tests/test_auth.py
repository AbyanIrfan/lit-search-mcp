import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from lit_search_mcp.auth import Auth0TokenVerifier

DOMAIN = "test-tenant.auth0.com"
AUDIENCE = "https://lit-search-mcp"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ATTACKER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJWKS:
    """Stands in for Auth0's key endpoint: always returns our test public key."""
    def get_signing_key_from_jwt(self, token):
        return type("SigningKey", (), {"key": KEY.public_key()})()


def make_token(key=KEY, algorithm="RS256", **overrides):
    claims = {
        "iss": f"https://{DOMAIN}/",
        "aud": AUDIENCE,
        "sub": "client123@clients",
        "azp": "client123",
        "scope": "search:papers",
        "exp": int(time.time()) + 300,
    }
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm=algorithm)


@pytest.fixture
def verifier():
    return Auth0TokenVerifier(DOMAIN, AUDIENCE, jwks_client=FakeJWKS())


async def test_valid_token_accepted(verifier):
    result = await verifier.verify_token(make_token())
    assert result is not None
    assert result.client_id == "client123"
    assert result.scopes == ["search:papers"]


async def test_expired_token_rejected(verifier):
    assert await verifier.verify_token(make_token(exp=int(time.time()) - 10)) is None


async def test_wrong_audience_rejected(verifier):
    assert await verifier.verify_token(make_token(aud="https://some-other-api")) is None


async def test_wrong_issuer_rejected(verifier):
    assert await verifier.verify_token(make_token(iss="https://evil.example.com/")) is None


async def test_forged_signature_rejected(verifier):
    assert await verifier.verify_token(make_token(key=ATTACKER_KEY)) is None


async def test_hs256_algorithm_swap_rejected(verifier):
    forged = make_token(key="x" * 32, algorithm="HS256")
    assert await verifier.verify_token(forged) is None


async def test_garbage_rejected(verifier):
    assert await verifier.verify_token("not-a-jwt") is None