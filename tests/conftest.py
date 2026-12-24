"""Shared pytest fixtures."""
import os
import tempfile

os.environ.setdefault("VOXYRN_SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("VOXYRN_ADMIN_USER", "admin")
os.environ.setdefault("VOXYRN_ADMIN_PASSWORD", "test-password-123")
os.environ.setdefault("VOXYRN_COOKIE_SECURE", "0")
os.environ.setdefault("VOXYRN_COMPLIANCE_BYPASS", "1")
os.environ.setdefault("VOXYRN_REQUIRE_LOGIN", "1")
os.environ.setdefault(
    "VOXYRN_USERS_FILE",
    os.path.join(tempfile.mkdtemp(prefix="voxyrn-test-users-"), "users.json"),
)

import re

import pytest


@pytest.fixture(autouse=True)
def _reset_groq_pool_singleton():
    import src.groq_pool as gp

    gp._pool_singleton = None
    yield
    gp._pool_singleton = None


def login_form_csrf(client) -> str:
    page = client.get("/login")
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text or "")
    assert match, "login page missing csrf_token"
    return match.group(1)
