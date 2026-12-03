"""OAuth 2.1 endpoints of the MCP server (see app.services.mcp_oauth): discovery, dynamic registration, authorize
(Google sign-in of a consultant or the admin, then a consent page), token (authorization code + PKCE, refresh)."""

import hmac
import html
import logging
import secrets
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.config import get_config
from app.db import get_db
from app.deps import get_sso
from app.models import StaffUser
from app.services import mcp_oauth as oauth
from app.services.google_sso import new_pkce

log = logging.getLogger(__name__)

router = APIRouter()

CONSENT_COOKIE = "iaf_mcp_consent"
CONSENT_PATH = "/api/mcp/oauth"
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _enabled() -> None:
    if not get_config().sso_enabled:
        raise HTTPException(404)


def _error(error: str, description: str = "", status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status, headers=NO_STORE)


# --- discovery ---------------------------------------------------------------------------------------------------


@router.get("/.well-known/oauth-protected-resource/api/mcp")
@router.get("/.well-known/oauth-protected-resource")
def protected_resource():
    _enabled()
    return {
        "resource": oauth.resource_url(),
        "authorization_servers": [oauth.issuer()],
        "bearer_methods_supported": ["header"],
        "scopes_supported": [oauth.SCOPE],
    }


@router.get("/.well-known/oauth-authorization-server/api/mcp")
@router.get("/.well-known/oauth-authorization-server")
def authorization_server():
    _enabled()
    prefix = f"{oauth.resource_url()}/oauth"
    return {
        "issuer": oauth.issuer(),
        "authorization_endpoint": f"{prefix}/authorize",
        "token_endpoint": f"{prefix}/token",
        "registration_endpoint": f"{prefix}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [oauth.SCOPE],
    }


# --- registration ------------------------------------------------------------------------------------------------


@router.post("/api/mcp/oauth/register")
async def register(request: Request):
    _enabled()
    try:
        body = await request.json()
    except ValueError:
        return _error("invalid_client_metadata", "JSON illisible.")
    if not isinstance(body, dict):
        return _error("invalid_client_metadata", "Objet JSON attendu.")
    uris = body.get("redirect_uris")
    name = body.get("client_name")
    try:
        client_id = oauth.register_client(
            name if isinstance(name, str) else "", uris if isinstance(uris, list) else []
        )
    except oauth.OAuthError as e:
        return _error(e.error, e.description)
    return JSONResponse(
        {
            "client_id": client_id,
            "client_name": oauth.load_client(client_id).name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        201,
        headers=NO_STORE,
    )


# --- authorize ---------------------------------------------------------------------------------------------------


def _redirect_with(redirect_uri: str, state: str | None, **params: str) -> RedirectResponse:
    query = {**params, **({"state": state} if state else {})}
    sep = "&" if urlparse(redirect_uri).query else "?"
    return RedirectResponse(f"{redirect_uri}{sep}{urlencode(query)}", 302, headers=NO_STORE)


def refuse(request: dict, error: str) -> RedirectResponse:
    """Send the refusal back to the client (the redirect URI was validated when the request started)."""
    return _redirect_with(request["redirect_uri"], request.get("state"), error=error)


@router.get("/api/mcp/oauth/authorize")
def authorize(
    request: Request,
    client_id: str = "",
    redirect_uri: str = "",
    response_type: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "",
    state: str | None = None,
    sso=Depends(get_sso),
):
    _enabled()
    # Until the client and its redirect URI are known, the error is shown here, never redirected.
    try:
        client = oauth.load_client(client_id)
    except oauth.OAuthError as e:
        return _error(e.error, e.description)
    if redirect_uri not in client.redirect_uris:
        return _error("invalid_request", "redirect_uri non enregistrée pour ce client.")
    pending = {"client_id": client_id, "redirect_uri": redirect_uri, "state": (state or "")[:500] or None}
    if response_type != "code":
        return refuse(pending, "unsupported_response_type")
    if code_challenge_method != "S256" or not (43 <= len(code_challenge) <= 128):
        return refuse(pending, "invalid_request")
    pending["challenge"] = code_challenge

    from app.routers.auth import FLOW_COOKIE, FLOW_MAX_AGE, FLOW_PATH, redirect_uri as google_redirect_uri

    google_state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    verifier, challenge = new_pkce()
    url = sso.authorization_url(
        redirect_uri=google_redirect_uri(), state=google_state, nonce=nonce, code_challenge=challenge, login_hint=None
    )
    response = RedirectResponse(url, 302, headers=NO_STORE)
    flow = {"state": google_state, "nonce": nonce, "verifier": verifier, "role": "consultant", "mcp": pending}
    response.set_cookie(
        FLOW_COOKIE,
        URLSafeTimedSerializer(get_config().session_secret, salt="google-sign-in").dumps(flow),
        max_age=FLOW_MAX_AGE,
        httponly=True,
        secure=get_config().cookie_secure,
        samesite="lax",
        path=FLOW_PATH,
    )
    return response


def consent_redirect(pending: dict, user_id: int) -> RedirectResponse:
    """After Google: the consent page, with the signed-in user kept in a Lax cookie (Strict is not sent after the redirect from Google)."""
    response = RedirectResponse(f"{CONSENT_PATH}/consent", 302, headers=NO_STORE)
    response.set_cookie(
        CONSENT_COOKIE,
        oauth.dump_consent(pending, user_id),
        max_age=oauth.PENDING_MAX_AGE,
        httponly=True,
        secure=get_config().cookie_secure,
        samesite="lax",
        path=CONSENT_PATH,
    )
    return response


PAGE = """<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Autoriser l'accès</title>
<style>body{{font:16px system-ui,sans-serif;max-width:30rem;margin:12vh auto;padding:0 1rem;color:#1a1a1a}}
a.b{{display:inline-block;padding:.7rem 1.2rem;border-radius:.5rem;text-decoration:none;margin-right:.5rem;
border:1px solid #1a1a1a;color:#1a1a1a}}a.ok{{background:#1a1a1a;color:#fff}}code{{background:#f0f0f0;padding:0 .3rem}}</style>
<h1>Autoriser l'accès&nbsp;?</h1>
<p><strong>{client}</strong> (<code>{host}</code>) demande à agir au nom de <strong>{user}</strong> : consulter les
rendez-vous terminés et soumettre des transcriptions pour des comptes rendus (brouillons à relire, aucun email
envoyé).</p>
<p>N'autorisez que si vous venez de connecter ce connecteur vous-même.</p>
<p><a class="b ok" href="{prefix}/approve?k={key}">Autoriser</a><a class="b" href="{prefix}/deny?k={key}">Refuser</a></p></html>"""


def _consent(token: str | None, db: Session, key: str | None = None, check_key: bool = False) -> tuple[dict, StaffUser]:
    if not token:
        raise HTTPException(400, "Demande expirée : relancez la connexion depuis le connecteur.")
    try:
        consent = oauth.load_consent(token)
    except oauth.OAuthError:
        raise HTTPException(400, "Demande expirée : relancez la connexion depuis le connecteur.")
    if check_key and not hmac.compare_digest(key or "", oauth.consent_key(token)):
        raise HTTPException(400, "Demande invalide : relancez la connexion depuis le connecteur.")
    user = db.get(StaffUser, consent["uid"])
    if user is None or not oauth.may_connect(user):
        raise HTTPException(403, "Accès retiré.")
    return consent, user


@router.get("/api/mcp/oauth/consent")
def consent_page(iaf_mcp_consent: str | None = Cookie(None), db: Session = Depends(get_db)):
    _enabled()
    consent, user = _consent(iaf_mcp_consent, db)
    client = oauth.load_client(consent["client_id"])
    body = PAGE.format(
        client=html.escape(client.name),
        host=html.escape(urlparse(consent["redirect_uri"]).netloc),
        user=html.escape(user.name or user.email),
        prefix=CONSENT_PATH,
        key=oauth.consent_key(iaf_mcp_consent),
    )
    return HTMLResponse(body, headers={**NO_STORE, "Referrer-Policy": "no-referrer"})


@router.get("/api/mcp/oauth/approve")
def approve(k: str | None = None, iaf_mcp_consent: str | None = Cookie(None), db: Session = Depends(get_db)):
    """A GET on purpose: the key of the consent page proves the click came from it, and a form POST would be blocked by
    the form-action CSP when it redirects to the client."""
    _enabled()
    consent, user = _consent(iaf_mcp_consent, db, k, True)
    response = _redirect_with(consent["redirect_uri"], consent.get("state"), code=oauth.issue_code(consent))
    response.delete_cookie(CONSENT_COOKIE, path=CONSENT_PATH)
    log.info("staff user %s authorized an MCP client", user.id)
    return response


@router.get("/api/mcp/oauth/deny")
def deny(k: str | None = None, iaf_mcp_consent: str | None = Cookie(None), db: Session = Depends(get_db)):
    _enabled()
    consent, _ = _consent(iaf_mcp_consent, db, k, True)
    response = refuse(consent, "access_denied")
    response.delete_cookie(CONSENT_COOKIE, path=CONSENT_PATH)
    return response


# --- token -------------------------------------------------------------------------------------------------------


@router.post("/api/mcp/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    _enabled()
    # application/x-www-form-urlencoded, read by hand: no python-multipart dependency for it.
    raw = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)

    def field(name: str) -> str:
        return raw.get(name, [""])[0]

    client_id, grant_type = field("client_id"), field("grant_type")
    try:
        oauth.load_client(client_id)
        if grant_type == "authorization_code":
            uid = oauth.redeem_code(field("code"), client_id, field("redirect_uri"), field("code_verifier"))
        elif grant_type == "refresh_token":
            uid = oauth.redeem_refresh(field("refresh_token"), client_id)
        else:
            return _error("unsupported_grant_type")
    except oauth.OAuthError as e:
        return _error(e.error, e.description, 401 if e.error == "invalid_client" else 400)
    user = db.get(StaffUser, uid)
    if user is None or not oauth.may_connect(user):
        return _error("invalid_grant", "Accès retiré.")
    return JSONResponse(oauth.issue_tokens(uid, client_id), headers=NO_STORE)
