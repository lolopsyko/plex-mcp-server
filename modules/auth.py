"""
OAuth 2.1 / OIDC authentication module for remote MCP connections.

This module provides JWT validation using JWKS from an external authorization server
(e.g., Authentik) to secure remote access to the MCP server.
"""

import os
import time
import jwt
import aiohttp
from typing import Optional, Dict, Any
from datetime import datetime, timedelta

from modules.safety import env_flag


class OAuthConfig:
    """Configuration for OAuth authentication."""
    
    def __init__(self):
        self._loaded = False
        self._enabled = None
        self._issuer = None
        self._server_url = None
        self._jwks_cache_ttl = None
        self._audience = None
        self._write_scope = None
        self._destructive_scope = None

    def _load(self):
        """Lazy load configuration from environment variables."""
        if not self._loaded:
            self._enabled = env_flag("MCP_OAUTH_ENABLED")
            self._issuer = os.getenv("MCP_OAUTH_ISSUER", "")
            self._server_url = os.getenv("MCP_SERVER_URL", "")
            self._jwks_cache_ttl = int(os.getenv("MCP_OAUTH_JWKS_CACHE_TTL", "3600"))
            self._audience = os.getenv("MCP_OAUTH_AUDIENCE", "")
            self._write_scope = os.getenv("MCP_OAUTH_WRITE_SCOPE", "").strip()
            self._destructive_scope = os.getenv("MCP_OAUTH_DESTRUCTIVE_SCOPE", "").strip()
            self._loaded = True
            
    def reload(self):
        """Explicitly reset configuration to force a reload from environment."""
        self._loaded = False
        self._load()
    
    @property
    def enabled(self):
        self._load()
        return self._enabled
    
    @property
    def issuer(self):
        self._load()
        return self._issuer
    
    @property
    def server_url(self):
        self._load()
        return self._server_url
    
    @property
    def jwks_cache_ttl(self):
        self._load()
        return self._jwks_cache_ttl

    @property
    def audience(self):
        """Expected `aud` claim (the OAuth client ID). Empty disables the check,
        since Authentik sets aud to the client ID rather than the resource URL."""
        self._load()
        return self._audience

    @property
    def write_scope(self):
        """Scope required by tools that change anything. Empty allows every valid token."""
        self._load()
        return self._write_scope

    @property
    def destructive_scope(self):
        """Scope required by destructive tools. Falls back to write_scope."""
        self._load()
        return self._destructive_scope or self._write_scope
    
    @property
    def resource_server_url(self):
        return self.server_url
        
    def is_valid(self) -> bool:
        """Check if OAuth configuration is valid."""
        if not self.enabled:
            return True
        return bool(self.issuer and self.server_url)


# Global config instance
oauth_config = OAuthConfig()


def token_scopes(claims: Optional[Dict[str, Any]]) -> set:
    """Scopes granted to a token, from the `scope` or `scp` claim."""
    scopes = set()
    for name in ("scope", "scp"):
        value = (claims or {}).get(name) or []
        scopes.update(value.split() if isinstance(value, str) else value)
    return scopes


def missing_scope(annotations, claims: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return the scope a caller lacks for a tool, or None when the call is allowed.

    A tool without annotations is treated as destructive.
    """
    if annotations and annotations.readOnlyHint:
        return None
    if annotations and annotations.destructiveHint is False:
        needed = oauth_config.write_scope
    else:
        needed = oauth_config.destructive_scope
    return needed if needed and needed not in token_scopes(claims) else None


_discovery_cache: Dict[str, str] = {}


async def get_jwks_uri(issuer: str, session: aiohttp.ClientSession) -> str:
    """
    Fetch the JWKS URI from the OIDC discovery endpoint.
    
    Args:
        issuer: The OAuth issuer URL
        
    Returns:
        JWKS URI string
    """
    if issuer in _discovery_cache:
        return _discovery_cache[issuer]
    discovery_url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    try:
        async with session.get(discovery_url) as response:
            response.raise_for_status()
            metadata = await response.json()
        uri = metadata.get("jwks_uri", "")
        if uri:
            _discovery_cache.clear()
            _discovery_cache[issuer] = uri
        return uri
    except Exception as e:
        raise ValueError(f"Failed to fetch OIDC discovery metadata: {str(e)}")


JWKS_REFRESH_INTERVAL = 30  # seconds between refetches caused by unknown keys
SIGNING_ALGORITHMS = ["RS256", "ES256"]


class JWKSCache:
    """Cache for JWKS keys with TTL."""
    
    def __init__(self, ttl_seconds: Optional[int] = None):
        self._ttl_seconds = ttl_seconds
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_time: Optional[datetime] = None
        self._cache_uri: Optional[str] = None
        self._last_fetch = float("-inf")
        
    def may_refresh(self) -> bool:
        """Whether an unknown key may trigger a refetch. Limited, as anyone can send one."""
        return time.monotonic() - self._last_fetch >= JWKS_REFRESH_INTERVAL
        
    async def get_jwks(self, jwks_uri: str, session: aiohttp.ClientSession, refresh: bool = False) -> Dict[str, Any]:
        """
        Fetch JWKS from the URI, using cache if valid.
        
        Args:
            jwks_uri: The JWKS endpoint URI
            refresh: Ignore the cached keys
            
        Returns:
            JWKS dictionary
        """
        now = datetime.now()
        
        # Check if cache is valid
        if not refresh and self._cache and self._cache_time and self._cache_uri == jwks_uri:
            ttl = self._ttl_seconds if self._ttl_seconds is not None else oauth_config.jwks_cache_ttl
            if (now - self._cache_time) < timedelta(seconds=ttl):
                return self._cache
        
        # Fetch fresh JWKS
        self._last_fetch = time.monotonic()
        try:
            async with session.get(jwks_uri) as response:
                response.raise_for_status()
                self._cache = await response.json()
            self._cache_time = datetime.now()
            self._cache_uri = jwks_uri
            return self._cache
        except Exception as e:
            raise ValueError(f"Failed to fetch JWKS: {str(e)}")


# Global JWKS cache - uses dynamic TTL from oauth_config if not specified
jwks_cache = JWKSCache()


def _find_key(jwks: Dict[str, Any], kid: Optional[str]) -> Optional[Dict[str, Any]]:
    return next((key for key in jwks.get("keys", []) if key.get("kid") == kid), None)


async def validate_token(token: str) -> Dict[str, Any]:
    """
    Validate a JWT access token using JWKS from the configured issuer.
    
    Args:
        token: The JWT access token to validate
        
    Returns:
        Decoded token payload if valid
        
    Raises:
        ValueError: If token is invalid or configuration is missing
    """
    if not oauth_config.is_valid():
        raise ValueError("OAuth is not properly configured")
    
    try:
        # Fetch metadata without blocking the HTTP server's event loop. Reuse
        # one connection pool for discovery and keys; cached requests do no I/O.
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5)
        ) as session:
            jwks_uri = await get_jwks_uri(oauth_config.issuer, session)
            if not jwks_uri:
                raise ValueError("JWKS URI not found in OIDC metadata")
            jwks = await jwks_cache.get_jwks(jwks_uri, session)

            # Find the key named in the token header
            kid = jwt.get_unverified_header(token).get("kid")
            jwk = _find_key(jwks, kid)
            if jwk is None and jwks_cache.may_refresh():
                # The provider may have rotated its keys since they were cached
                jwks = await jwks_cache.get_jwks(jwks_uri, session, refresh=True)
                jwk = _find_key(jwks, kid)
        
        if jwk is None:
            raise ValueError(f"No matching key found for kid: {kid}")
        signing_key = jwt.PyJWK.from_dict(jwk)
        
        # Audience is only enforced when MCP_OAUTH_AUDIENCE is configured, so a
        # provider shared by several clients can't have one client's tokens
        # accepted by another.
        audience = oauth_config.audience or None
        payload = jwt.decode(
            token,
            signing_key,  # Also pins the algorithm to the key's own type
            algorithms=SIGNING_ALGORITHMS,
            issuer=oauth_config.issuer,
            audience=audience,
            options={
                "require": ["exp"],  # A token without expiry would be valid forever
                "verify_signature": True,
                "verify_exp": True,
                "verify_aud": bool(audience),
                "verify_iss": True
            }
        )
        
        return payload
        
    except jwt.ExpiredSignatureError:
        raise ValueError("Token has expired")
    except jwt.InvalidAudienceError:
        raise ValueError("Invalid token audience")
    except jwt.InvalidIssuerError:
        raise ValueError("Invalid token issuer")
    except jwt.InvalidTokenError as e:
        raise ValueError(f"Invalid token: {str(e)}")
    except Exception as e:
        raise ValueError(f"Token validation failed: {str(e)}")


def extract_bearer_token(authorization_header: Optional[str]) -> Optional[str]:
    """
    Extract Bearer token from Authorization header.
    
    Args:
        authorization_header: The Authorization header value
        
    Returns:
        The token string if found, None otherwise
    """
    if not authorization_header:
        return None
    
    parts = authorization_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    
    return parts[1]


def get_protected_resource_metadata() -> Dict[str, Any]:
    """
    Generate OAuth 2.0 Protected Resource Metadata (RFC 9728).
    
    Returns:
        Metadata dictionary
    """
    scopes = sorted({s for s in (oauth_config.write_scope, oauth_config.destructive_scope) if s})
    return {
        **({"scopes_supported": scopes} if scopes else {}),
        "resource": oauth_config.resource_server_url,
        "authorization_servers": [oauth_config.server_url],  # Point to MCP server, not Authentik
        "bearer_methods_supported": ["header"],
        "resource_signing_alg_values_supported": SIGNING_ALGORITHMS,
        "resource_documentation": "https://github.com/vladimir-tutin/plex-mcp-server"
    }


def get_www_authenticate_header() -> str:
    """
    Generate WWW-Authenticate header for 401 responses (RFC 9728).
    
    Returns:
        WWW-Authenticate header value
    """
    metadata_url = f"{oauth_config.resource_server_url.rstrip('/')}/.well-known/oauth-protected-resource"
    return f'Bearer resource_metadata="{metadata_url}"'
