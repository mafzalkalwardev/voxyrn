"""Fresh local installs can create an admin via /setup when none exists."""
from __future__ import annotations

import os

from fastapi.testclient import TestClient


def test_setup_creates_admin_on_clean_data_dir(tmp_path, monkeypatch):
    home = tmp_path / "agent_home"
    home.mkdir()
    users = home / "data" / "users.json"
    monkeypatch.setenv("INDUS_AGENT_HOME", str(home))
    monkeypatch.setenv("VOXYRN_USERS_FILE", str(users))
    monkeypatch.delenv("VOXYRN_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("VOXYRN_SERVER", raising=False)
    monkeypatch.setenv("VOXYRN_COOKIE_SECURE", "0")
    monkeypatch.setenv("VOXYRN_SECRET_KEY", "setup-test-secret")

    from src.auth import admin_exists, reset_rate_limits
    from src.web_app import app

    reset_rate_limits()
    assert admin_exists() is False

    client = TestClient(app, client=("127.0.0.1", 50000))
    page = client.get("/login")
    import re

    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match
    csrf = match.group(1)
    response = client.post(
        "/setup",
        data={"username": "freshadmin", "password": "fresh-admin-pass", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/users"
    assert admin_exists() is True

    blocked = client.post(
        "/setup",
        data={"username": "another", "password": "another-pass-1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert blocked.status_code == 403


def test_setup_refused_in_server_mode(tmp_path, monkeypatch):
    users = tmp_path / "users.json"
    monkeypatch.setenv("VOXYRN_USERS_FILE", str(users))
    monkeypatch.delenv("VOXYRN_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("VOXYRN_SERVER", "1")
    monkeypatch.setenv("VOXYRN_COOKIE_SECURE", "0")
    monkeypatch.setenv("VOXYRN_SECRET_KEY", "setup-test-secret")

    from src.auth import reset_rate_limits
    from src.web_app import app

    reset_rate_limits()
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.post(
        "/setup",
        data={"username": "freshadmin", "password": "fresh-admin-pass"},
    )
    assert response.status_code == 403


def test_setup_refused_behind_forwarded_for(tmp_path, monkeypatch):
    users = tmp_path / "users.json"
    monkeypatch.setenv("VOXYRN_USERS_FILE", str(users))
    monkeypatch.delenv("VOXYRN_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("VOXYRN_SERVER", raising=False)
    monkeypatch.setenv("VOXYRN_COOKIE_SECURE", "0")
    monkeypatch.setenv("VOXYRN_SECRET_KEY", "setup-test-secret")

    from src.auth import reset_rate_limits
    from src.web_app import app

    reset_rate_limits()
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.post(
        "/setup",
        data={"username": "freshadmin", "password": "fresh-admin-pass"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert response.status_code == 403


def test_seed_agents_only_after_admin(tmp_path, monkeypatch):
    users = tmp_path / "users.json"
    seed_dir = tmp_path / "seeds"
    monkeypatch.setenv("VOXYRN_USERS_FILE", str(users))
    monkeypatch.setenv("VOXYRN_SEED_PASSWORD_DIR", str(seed_dir))
    monkeypatch.setenv("VOXYRN_SEED_AGENTS", "AgentOne:demo-script:demo-list")
    monkeypatch.delenv("VOXYRN_ADMIN_PASSWORD", raising=False)

    from src.auth import create_user, list_public_users, seed_agents_from_env, verify_password
    import json

    assert seed_agents_from_env() == []
    assert list_public_users() == []

    create_user("boss", "boss-password-1", role="admin")
    created = seed_agents_from_env()
    assert len(created) == 1
    assert created[0]["username"] == "AgentOne"
    secret = (seed_dir / "AgentOne.password").read_text(encoding="utf-8").strip()
    stored = json.loads(users.read_text(encoding="utf-8"))["users"]
    record = next(row for row in stored if row["username"] == "AgentOne")
    assert verify_password(secret, record["password_hash"])
    if os.name == "posix":
        assert (seed_dir / "AgentOne.password").stat().st_mode & 0o077 == 0
