"""OAuth 2.1 of the MCP server: the app is its own authorization server, staff sign in through Google (app.auth).

Everything is a signed, time-limited token (itsdangerous, SESSION_SECRET), so there is nothing to store:

- client_id: dynamic client registration (RFC 7591) returns the registered redirect URIs and name, signed.
- code: authorization code, 60 s, bound to the client, redirect URI, PKCE challenge (S256) and staff user.
- access token: 1 h, refresh token: 30 days. Both carry the staff user id: the user's role and `active` flag are
  read from the database on every call, so removing a consultant cuts the connector at once.
"""

import base64
import hashlib
import hmac
from dataclasses import dataclass
from urllib.parse import urlparse

from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.config import get_config

CODE_MAX_AGE = 60
ACCESS_MAX_AGE = 3600
REFRESH_MAX_AGE = 30 * 24 * 3600
PENDING_MAX_AGE = 10 * 60
SCOPE = "mcp"
MAX_REDIRECT_URIS = 5


class OAuthError(Exception):
    def __init__(self, error: str, description: str = ""):
        super().__init__(error)
        self.error = error
        self.description = description


def _serializer(kind: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_config().session_secret, salt=f"mcp-oauth-{kind}")


def _load(kind: str, token: str, max_age: int) -> dict:
    try:
        payload = _serializer(kind).loads(token, max_age=max_age)
    except BadSignature:
        raise OAuthError("invalid_grant", "Jeton invalide ou expiré.")
    if not isinstance(payload, dict):
        raise OAuthError("invalid_grant", "Jeton invalide.")
    return payload


def base_url() -> str:
    return get_config().public_base_url.rstrip("/")


def resource_url() -> str:
    return f"{base_url()}/api/mcp"


def issuer() -> str:
    return resource_url()


def metadata_urls() -> tuple[str, str]:
    """(protected resource, authorization server) metadata documents, at the root as RFC 8414 / 9728 want."""
    return (
        f"{base_url()}/.well-known/oauth-protected-resource/api/mcp",
        f"{base_url()}/.well-known/oauth-authorization-server/api/mcp",
    )


def www_authenticate(error: str | None = None) -> str:
    value = f'Bearer resource_metadata="{metadata_urls()[0]}"'
    return f'{value}, error="{error}"' if error else value


# --- redirect URIs -----------------------------------------------------------------------------------------------


def valid_redirect_uri(uri: str) -> bool:
    """https only (http for a loopback client such as a local tool), no fragment, no credentials."""
    if not isinstance(uri, str) or len(uri) > 500:
        return False
    parts = urlparse(uri)
    if parts.fragment or parts.username or parts.password or not parts.hostname:
        return False
    loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
    return parts.scheme == "https" or (parts.scheme == "http" and loopback)


# --- clients -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Client:
    name: str
    redirect_uris: tuple[str, ...]


def register_client(name: str, redirect_uris: list[str]) -> str:
    if not redirect_uris or len(redirect_uris) > MAX_REDIRECT_URIS or not all(valid_redirect_uri(u) for u in redirect_uris):
        raise OAuthError("invalid_redirect_uri", "redirect_uris : 1 à 5 adresses https.")
    return _serializer("client").dumps({"n": name[:80] or "Application", "r": redirect_uris})


def load_client(client_id: str) -> Client:
    try:
        payload = _serializer("client").loads(client_id)
    except BadSignature:
        raise OAuthError("invalid_client", "Client inconnu.")
    return Client(payload["n"], tuple(payload["r"]))


# --- PKCE --------------------------------------------------------------------------------------------------------


def s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def check_pkce(challenge: str, verifier: str) -> None:
    if not (43 <= len(verifier) <= 128) or not hmac.compare_digest(s256(verifier), challenge):
        raise OAuthError("invalid_grant", "Vérificateur PKCE incorrect.")


# --- authorization request kept between Google and the consent page -------------------------------------------------


def dump_pending(request: dict) -> str:
    return _serializer("pending").dumps(request)


def load_pending(token: str) -> dict:
    return _load("pending", token, PENDING_MAX_AGE)


def dump_consent(request: dict, user_id: int) -> str:
    return _serializer("consent").dumps({**request, "uid": user_id})


def load_consent(token: str) -> dict:
    return _load("consent", token, PENDING_MAX_AGE)


def consent_key(token: str) -> str:
    """Shown only on the consent page and required by approve/deny: a link opened from another site carries the
    (Lax) cookie but cannot know this key."""
    return hmac.new(get_config().session_secret.encode(), f"mcp-consent-key:{token}".encode(), hashlib.sha256).hexdigest()[:32]


# --- codes and tokens --------------------------------------------------------------------------------------------


def issue_code(consent: dict) -> str:
    keys = ("client_id", "redirect_uri", "challenge", "uid")
    return _serializer("code").dumps({k: consent[k] for k in keys})


def redeem_code(code: str, client_id: str, redirect_uri: str, verifier: str) -> int:
    """The staff user id, if the code is valid for exactly this client, redirect URI and PKCE verifier."""
    payload = _load("code", code, CODE_MAX_AGE)
    if payload["client_id"] != client_id or payload["redirect_uri"] != redirect_uri:
        raise OAuthError("invalid_grant", "Code émis pour un autre client.")
    check_pkce(payload["challenge"], verifier)
    return payload["uid"]


def issue_tokens(user_id: int, client_id: str) -> dict:
    return {
        "access_token": _serializer("access").dumps({"uid": user_id}),
        "token_type": "Bearer",
        "expires_in": ACCESS_MAX_AGE,
        "refresh_token": _serializer("refresh").dumps({"uid": user_id, "cid": client_id}),
        "scope": SCOPE,
    }


def redeem_refresh(token: str, client_id: str) -> int:
    payload = _load("refresh", token, REFRESH_MAX_AGE)
    if payload["cid"] != client_id:
        raise OAuthError("invalid_grant", "Jeton émis pour un autre client.")
    return payload["uid"]


def access_user_id(token: str) -> int:
    return _load("access", token, ACCESS_MAX_AGE)["uid"]


def may_connect(user) -> bool:
    """Any active staff user: a consultant or the admin (the table requires at least one of the two roles)."""
    return user.has_role("consultant") or user.has_role("admin")
