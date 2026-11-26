"""The Deriv token must never be echoed to clients, and the optional API key must gate /api/*."""

import pytest

from app.server import app

TOKEN = "pat_super_secret_token_value"


@pytest.fixture
def client(monkeypatch):
    from app.server import AUTH

    monkeypatch.delenv("COMMUNITY_API_KEY", raising=False)
    monkeypatch.delenv("COMMUNITY_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("COMMUNITY_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("COMMUNITY_AUTH_REQUIRED", raising=False)
    AUTH.clear_for_tests()
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        test_client.post("/api/reset")
        yield test_client
        AUTH.clear_for_tests()


def test_config_and_bootstrap_never_return_the_token(client):
    saved = client.post("/api/config", json={"deriv_app_id": "1089", "deriv_token": TOKEN})
    assert saved.status_code == 200
    assert TOKEN not in saved.get_data(as_text=True)
    assert saved.get_json()["settings"]["deriv_token_set"] is True

    boot = client.get("/api/bootstrap")
    assert TOKEN not in boot.get_data(as_text=True)
    settings = boot.get_json()["settings"]
    assert settings["deriv_token"] == ""
    assert settings["deriv_token_set"] is True
    assert settings["deriv_token_mode"] == "pat"


def test_saving_without_a_token_keeps_the_stored_one(client):
    client.post("/api/config", json={"deriv_app_id": "1089", "deriv_token": TOKEN})
    client.post("/api/config", json={"deriv_token": "", "risk_profile": "conservative"})
    from app.server import load_state

    assert load_state()["settings"]["deriv_token"] == TOKEN


def test_clear_deriv_token_forgets_it(client):
    client.post("/api/config", json={"deriv_token": TOKEN})
    cleared = client.post("/api/config", json={"clear_deriv_token": True})
    assert cleared.get_json()["settings"]["deriv_token_set"] is False


def test_deriv_client_preserves_alphanumeric_pat_app_id():
    from app.deriv_service import DerivCommunityClient

    client = DerivCommunityClient(app_id="34Wlf1aCGIjxxnkCqBz1K", token=TOKEN)
    assert client.app_id == "34Wlf1aCGIjxxnkCqBz1K"


def test_deriv_active_symbols_uses_current_request_schema(monkeypatch):
    from app.deriv_service import DerivCommunityClient

    client = DerivCommunityClient(app_id="app-id", token=TOKEN)
    sent = []
    monkeypatch.setattr(client, "send", lambda payload: sent.append(payload) or {"active_symbols": []})

    client.get_active_symbols()

    assert sent == [{"active_symbols": "brief"}]


def test_api_key_is_optional_by_default(client):
    assert client.get("/api/bootstrap").status_code == 200


def test_api_key_gates_everything_but_health(client, monkeypatch):
    monkeypatch.setenv("COMMUNITY_API_KEY", "letmein")
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/bootstrap").status_code == 401
    assert client.get("/api/bootstrap", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/api/live-trades/open", json={}).status_code == 401
    assert client.get("/api/bootstrap", headers={"X-API-Key": "letmein"}).status_code == 200


def test_public_suggestions_are_shareable_without_api_key(client, monkeypatch):
    monkeypatch.setenv("COMMUNITY_API_KEY", "letmein")
    page = client.get("/suggestions")
    proxied_page = client.get("/api/public/suggestions-page")
    feed = client.get("/api/public/signals")

    assert page.status_code == 200
    assert "Market opportunities" in page.get_data(as_text=True)
    assert proxied_page.status_code == 200
    assert "Market opportunities" in proxied_page.get_data(as_text=True)
    assert feed.status_code == 200
    assert set(feed.get_json()) == {"generated_at", "last_updated", "signals", "signal_count", "disclaimer"}
    assert TOKEN not in feed.get_data(as_text=True)


def test_cors_only_allows_local_dashboard_origins_by_default(client):
    allowed = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert allowed.headers.get("Access-Control-Allow-Origin") == "http://localhost:5173"
    blocked = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in blocked.headers


def test_account_setup_login_logout_and_password_change(client):
    # Initially no users -> auth not yet enforced
    status0 = client.get("/api/auth/status").get_json()
    assert status0["enabled"] is False
    assert status0["has_users"] is False

    # Short password rejected
    bad = client.post("/api/auth/setup", json={"username": "admin", "password": "123"})
    assert bad.status_code == 400

    # Create initial admin account -> returns signed token + sets HttpOnly cookie
    setup = client.post("/api/auth/setup", json={"username": "trader1", "password": "StrongPassword123!"})
    assert setup.status_code == 200
    token1 = setup.get_json()["token"]
    assert token1 and setup.get_json()["user"]["username"] == "trader1"

    # Second setup attempt is blocked (strangers cannot register)
    dup = client.post("/api/auth/setup", json={"username": "hacker", "password": "StrongPassword123!"})
    assert dup.status_code == 409

    # Logout clears cookie -> private APIs are now strictly 401 while /suggestions stays public
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/bootstrap").status_code == 401
    assert client.get("/api/bootstrap").get_json()["auth_required"] is True
    assert client.get("/suggestions").status_code == 200
    assert client.get("/api/public/signals").status_code == 200
    assert client.get("/api/health").status_code == 200

    # Wrong password rejected
    assert client.post("/api/auth/login", json={"username": "trader1", "password": "wrong"}).status_code == 401

    # Valid login unlocks private endpoints
    login = client.post("/api/auth/login", json={"username": "trader1", "password": "StrongPassword123!"})
    assert login.status_code == 200
    assert client.get("/api/bootstrap").status_code == 200

    # Changing password invalidates old tokens
    chg = client.post(
        "/api/auth/password",
        json={"current_password": "StrongPassword123!", "new_password": "NewStrongPassword456!"},
    )
    assert chg.status_code == 200
    new_token = chg.get_json()["token"]
    client.post("/api/auth/logout")
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {token1}"}).status_code == 401
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {new_token}"}).status_code == 200


def test_env_admin_locks_app_immediately_and_rate_limits_failures(client, monkeypatch):
    monkeypatch.setenv("COMMUNITY_ADMIN_USERNAME", "owner")
    monkeypatch.setenv("COMMUNITY_ADMIN_PASSWORD", "EnvSecretPass99!")

    assert client.get("/api/bootstrap").status_code == 401
    for _ in range(5):
        resp = client.post("/api/auth/login", json={"username": "owner", "password": "bad"})
        assert resp.status_code == 401
    locked = client.post("/api/auth/login", json={"username": "owner", "password": "EnvSecretPass99!"})
    assert locked.status_code == 429
