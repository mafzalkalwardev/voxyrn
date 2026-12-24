"""Authentication, CSRF, and admin user creation."""
from fastapi.testclient import TestClient

from src.auth import ensure_bootstrap_admin, reset_rate_limits
from src.web_app import app
from tests.conftest import login_form_csrf


def setup_function():
    reset_rate_limits()
    ensure_bootstrap_admin()


def test_anonymous_api_is_rejected():
    client = TestClient(app)
    response = client.get("/api/run/status")
    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


def test_anonymous_console_redirects_to_login():
    client = TestClient(app)
    response = client.get("/dashboard", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_login_and_logout_round_trip():
    client = TestClient(app)
    denied = client.post("/api/settings", json={"agent_name": "Nope"})
    assert denied.status_code == 401

    page = client.get("/login")
    assert page.status_code == 200
    assert "csrf_token" in page.text
    form_csrf = login_form_csrf(client)

    login = client.post(
        "/login",
        data={"username": "admin", "password": "test-password-123", "csrf_token": form_csrf},
        follow_redirects=False,
    )
    assert login.status_code == 303
    csrf = client.cookies.get("voxyrn_csrf")
    assert csrf

    page = client.get("/dashboard")
    assert page.status_code == 200
    assert "Log out" in page.text

    missing = client.post("/api/run/stop")
    assert missing.status_code == 403

    stopped = client.post("/api/run/stop", headers={"X-CSRF-Token": csrf})
    assert stopped.status_code == 200

    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    again = client.get("/dashboard", follow_redirects=False)
    assert again.status_code == 303


def test_bad_password_is_rejected():
    client = TestClient(app)
    csrf = login_form_csrf(client)
    response = client.post(
        "/login",
        data={"username": "admin", "password": "not-the-password", "csrf_token": csrf},
    )
    assert response.status_code == 401
    assert "not accepted" in response.text


def test_login_rate_limit():
    client = TestClient(app)
    last = None
    for _ in range(8):
        csrf = login_form_csrf(client)
        last = client.post(
            "/login",
            data={"username": "admin", "password": "wrong-password", "csrf_token": csrf},
        )
    assert last is not None
    assert last.status_code == 401
    csrf = login_form_csrf(client)
    locked = client.post(
        "/login",
        data={"username": "admin", "password": "test-password-123", "csrf_token": csrf},
    )
    assert locked.status_code == 429


def test_admin_can_create_operator():
    client = TestClient(app)
    csrf = login_form_csrf(client)
    login = client.post(
        "/login",
        data={"username": "admin", "password": "test-password-123", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert login.status_code == 303
    csrf = client.cookies.get("voxyrn_csrf")
    created = client.post(
        "/admin/users",
        data={
            "username": "operator.one",
            "password": "operator-pass-1",
            "role": "operator",
            "csrf_token": csrf,
        },
    )
    assert created.status_code == 200
    assert "operator.one" in created.text

    other = TestClient(app)
    other_csrf = login_form_csrf(other)
    other_login = other.post(
        "/login",
        data={
            "username": "operator.one",
            "password": "operator-pass-1",
            "csrf_token": other_csrf,
        },
        follow_redirects=False,
    )
    assert other_login.status_code == 303
    denied = other.get("/admin/users")
    assert denied.status_code == 403


def test_healthz_is_public():
    client = TestClient(app)
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_local_console_opens_dashboard_without_login(monkeypatch):
    monkeypatch.delenv("VOXYRN_REQUIRE_LOGIN", raising=False)
    monkeypatch.delenv("VOXYRN_SERVER", raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))

    home = client.get("/", follow_redirects=False)
    assert home.status_code == 303
    assert home.headers["location"] == "/dashboard"

    login = client.get("/login", follow_redirects=False)
    assert login.status_code == 303
    assert login.headers["location"] == "/dashboard"

    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert "Log out" not in dashboard.text

    status = client.get("/api/run/status")
    assert status.status_code == 200


def test_local_console_still_requires_login_off_loopback(monkeypatch):
    monkeypatch.delenv("VOXYRN_REQUIRE_LOGIN", raising=False)
    monkeypatch.delenv("VOXYRN_SERVER", raising=False)
    client = TestClient(app, client=("192.168.1.20", 50000))
    response = client.get("/dashboard", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_server_mode_keeps_login_on_loopback(monkeypatch):
    monkeypatch.delenv("VOXYRN_REQUIRE_LOGIN", raising=False)
    monkeypatch.setenv("VOXYRN_SERVER", "1")
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.get("/dashboard", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
