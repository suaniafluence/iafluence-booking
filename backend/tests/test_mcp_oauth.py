"""OAuth 2.1 of the MCP server: discovery, registration, Google sign-in, consent, PKCE, refresh."""

import re
from urllib.parse import parse_qs, urlparse

import pytest
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import select

from app.config import get_config
from app.db import SessionLocal
from app.models import StaffUser
from app.services import mcp_oauth
from tests.conftest import google_sign_in

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = mcp_oauth.s256(VERIFIER)
AUTHORIZE = "/api/mcp/oauth/authorize"
TOKEN = "/api/mcp/oauth/token"


def signed(kind: str, payload: dict) -> str:
    return URLSafeTimedSerializer(get_config().session_secret, salt=f"mcp-oauth-{kind}").dumps(payload)


def register(client, uris=(REDIRECT,), name="Claude"):
    r = client.post("/api/mcp/oauth/register", json={"client_name": name, "redirect_uris": list(uris)})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def query(client_id, **over):
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "etat",
    }
    return params | over


def sign_in_and_get_code(client, client_id, email="admin@iafluence.test") -> str:
    """authorize -> Google -> consent page -> Authorizer, returning the authorization code."""
    start = client.get(AUTHORIZE, params=query(client_id), follow_redirects=False)
    assert start.status_code == 302, start.text
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    back = client.get(f"/api/auth/google/callback?code={email}|{state}&state={state}", follow_redirects=False)
    assert back.headers["location"] == "/api/mcp/oauth/consent", back.headers["location"]
    page = client.get("/api/mcp/oauth/consent")
    assert page.status_code == 200 and "Claude" in page.text and "claude.ai" in page.text
    key = re.search(r"approve\?k=([0-9a-f]+)", page.text).group(1)
    assert client.get("/api/mcp/oauth/approve", follow_redirects=False).status_code == 400
    done = client.get(f"/api/mcp/oauth/approve?k={key}", follow_redirects=False)
    target = urlparse(done.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == REDIRECT
    assert parse_qs(target.query)["state"] == ["etat"]
    return parse_qs(target.query)["code"][0]


def exchange(client, client_id, code, **over):
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER,
    }
    return client.post(TOKEN, data=data | over)


def connect(client) -> dict:
    """The whole flow, as a connector does it: the tokens of the first consultant."""
    client_id = register(client)
    r = exchange(client, client_id, sign_in_and_get_code(client, client_id))
    assert r.status_code == 200, r.text
    # The connector is another client than the browser that signed in.
    client.cookies.clear()
    return r.json()


# --- discovery and registration --------------------------------------------------------------------------------------


def test_discovery_documents(client):
    resource = client.get("/.well-known/oauth-protected-resource/api/mcp").json()
    assert resource["resource"] == "https://booking.iafluence.test/api/mcp"
    server = client.get("/.well-known/oauth-authorization-server/api/mcp").json()
    assert resource["authorization_servers"] == [server["issuer"]]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["authorization_endpoint"] == "https://booking.iafluence.test/api/mcp/oauth/authorize"
    assert server["token_endpoint_auth_methods_supported"] == ["none"]


@pytest.mark.parametrize(
    "uris", [[], ["http://evil.example/cb"], ["javascript:alert(1)"], [REDIRECT + "#frag"], ["https://u:p@x.fr/cb"], [REDIRECT] * 6]
)
def test_registration_refuses_unsafe_redirect_uris(client, uris):
    r = client.post("/api/mcp/oauth/register", json={"redirect_uris": uris})
    assert (r.status_code, r.json()["error"]) == (400, "invalid_redirect_uri")


def test_registration_accepts_a_loopback_http_uri(client):
    register(client, ["http://localhost:6274/callback"])


# --- authorize -------------------------------------------------------------------------------------------------------


def test_unknown_client_and_unregistered_redirect_are_never_redirected(client):
    r = client.get(AUTHORIZE, params=query("faux"), follow_redirects=False)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_client")
    r = client.get(AUTHORIZE, params=query(register(client), redirect_uri="https://evil.example/cb"), follow_redirects=False)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_request")


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": ""}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
    ],
)
def test_bad_requests_go_back_to_the_client(client, over, error):
    r = client.get(AUTHORIZE, params=query(register(client), **over), follow_redirects=False)
    target = urlparse(r.headers["location"])
    assert target.netloc == "claude.ai" and parse_qs(target.query) == {"error": [error], "state": ["etat"]}


def test_the_full_flow_and_the_tools_work(client):
    tokens = connect(client)
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert r.json()["result"] == {}


def test_a_non_staff_google_account_is_sent_back_to_the_client(client, fakes):
    client_id = register(client)
    start = client.get(AUTHORIZE, params=query(client_id), follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    back = client.get(f"/api/auth/google/callback?code=inconnu@exemple.fr|{state}&state={state}", follow_redirects=False)
    target = urlparse(back.headers["location"])
    assert target.netloc == "claude.ai" and parse_qs(target.query)["error"] == ["access_denied"]
    assert client.get("/api/mcp/oauth/consent").status_code == 400
    assert client.get("/api/mcp/oauth/approve", follow_redirects=False).status_code == 400


def test_a_google_cockpit_session_is_not_an_mcp_approval(client):
    google_sign_in(client)
    assert client.get("/api/mcp/oauth/approve", follow_redirects=False).status_code == 400


def test_denying_returns_access_denied(client):
    client_id = register(client)
    start = client.get(AUTHORIZE, params=query(client_id), follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    client.get(f"/api/auth/google/callback?code=admin@iafluence.test|{state}&state={state}", follow_redirects=False)
    assert client.get("/api/mcp/oauth/deny", follow_redirects=False).status_code == 400
    key = re.search(r"deny\?k=([0-9a-f]+)", client.get("/api/mcp/oauth/consent").text).group(1)
    r = client.get(f"/api/mcp/oauth/deny?k={key}", follow_redirects=False)
    assert parse_qs(urlparse(r.headers["location"]).query) == {"error": ["access_denied"], "state": ["etat"]}
    assert client.get("/api/mcp/oauth/approve", follow_redirects=False).status_code == 400


def test_the_consent_page_escapes_the_client_name(client):
    client_id = register(client, name="<script>alert(1)</script>")
    start = client.get(AUTHORIZE, params=query(client_id), follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    client.get(f"/api/auth/google/callback?code=admin@iafluence.test|{state}&state={state}", follow_redirects=False)
    page = client.get("/api/mcp/oauth/consent").text
    assert "<script>" not in page and "&lt;script&gt;" in page


# --- token -----------------------------------------------------------------------------------------------------------


def test_the_code_needs_the_right_verifier(client):
    client_id = register(client)
    code = sign_in_and_get_code(client, client_id)
    r = exchange(client, client_id, code, code_verifier="x" * 64)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")


@pytest.mark.parametrize("over", [{"redirect_uri": "https://claude.ai/autre"}, {"client_id": "other"}, {"code": "faux"}])
def test_the_code_is_bound_to_its_client_and_redirect(client, over):
    client_id = register(client)
    other = register(client, name="Autre")
    code = sign_in_and_get_code(client, client_id)
    if "client_id" in over:
        r = exchange(client, other, code)
    else:
        r = exchange(client, client_id, over.pop("code", code), **over)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_the_code_expires(client, monkeypatch):
    client_id = register(client)
    code = sign_in_and_get_code(client, client_id)
    monkeypatch.setattr(mcp_oauth, "CODE_MAX_AGE", -1)
    assert exchange(client, client_id, code).json()["error"] == "invalid_grant"


def test_unsupported_grant_type(client):
    r = client.post(TOKEN, data={"grant_type": "password", "client_id": register(client)})
    assert r.json()["error"] == "unsupported_grant_type"


def test_refresh_gives_new_tokens_to_the_same_client_only(client):
    client_id = register(client)
    tokens = exchange(client, client_id, sign_in_and_get_code(client, client_id)).json()
    data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
    assert client.post(TOKEN, data=data).status_code == 200
    other = client.post(TOKEN, data=data | {"client_id": register(client, name="Autre")})
    assert other.json()["error"] == "invalid_grant"
    access_as_refresh = client.post(TOKEN, data=data | {"refresh_token": tokens["access_token"]})
    assert access_as_refresh.json()["error"] == "invalid_grant"


def test_an_access_token_expires(client, monkeypatch):
    tokens = connect(client)
    monkeypatch.setattr(mcp_oauth, "ACCESS_MAX_AGE", -1)
    r = client.post(
        "/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert r.status_code == 401


def test_a_removed_consultant_cannot_refresh(client):
    client_id = register(client)
    tokens = exchange(client, client_id, sign_in_and_get_code(client, client_id)).json()
    with SessionLocal() as db:
        db.scalar(select(StaffUser)).active = False
        db.commit()
    data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
    assert client.post(TOKEN, data=data).json()["error"] == "invalid_grant"


def test_an_admin_without_the_consultant_role_can_connect(client):
    from tests.test_auth import add_user

    add_user("admin2@exemple.fr", is_consultant=False, is_admin=True)
    client_id = register(client)
    code = sign_in_and_get_code(client, client_id, "admin2@exemple.fr")
    assert exchange(client, client_id, code).status_code == 200


def test_an_inactive_staff_user_cannot_connect(client):
    from tests.test_auth import add_user

    add_user("parti@exemple.fr", active=False)
    client_id = register(client)
    start = client.get(AUTHORIZE, params=query(client_id), follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    back = client.get(f"/api/auth/google/callback?code=parti@exemple.fr|{state}&state={state}", follow_redirects=False)
    assert parse_qs(urlparse(back.headers["location"]).query)["error"] == ["access_denied"]
