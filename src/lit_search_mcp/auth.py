"""Auth0 JWT verification for the MCP server."""
import asyncio

import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier


class Auth0TokenVerifier(TokenVerifier):
    """Accepts only Auth0 JWTs with a valid signature, issuer, audience and expiry."""

    def __init__(self, domain: str, audience: str, jwks_client: jwt.PyJWKClient | None = None):
        self.issuer = f"https://{domain}/"
        self.audience = audience
        self.jwks = jwks_client or jwt.PyJWKClient(
            f"https://{domain}/.well-known/jwks.json", cache_keys=True
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            signing_key = await asyncio.to_thread(self.jwks.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError:
            return None  # any failure means "not a valid token" -> 401

        return AccessToken(
            token=token,
            client_id=claims.get("azp", claims["sub"]),
            scopes=claims.get("scope", "").split(),
            expires_at=claims["exp"],
            resource=self.audience,
        )