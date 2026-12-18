"""Deployment auth gate: enabled only when COGNIMAP_ACCESS_PASSWORD is set."""
from __future__ import annotations

import base64

from fastapi.testclient import TestClient

from app import main


def _basic(user: str, pw: str) -> dict:
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_auth_disabled_by_default(monkeypatch):
    monkeypatch.delenv("COGNIMAP_ACCESS_PASSWORD", raising=False)
    assert TestClient(main.app).get("/api/users").status_code == 200


def test_auth_gate_enforced_when_password_set(monkeypatch):
    monkeypatch.setenv("COGNIMAP_ACCESS_PASSWORD", "s3cret")
    monkeypatch.delenv("COGNIMAP_ACCESS_USER", raising=False)
    c = TestClient(main.app)
    r = c.get("/api/users")
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Basic")
    assert c.get("/api/users", headers=_basic("cognimap", "wrong")).status_code == 401
    assert c.get("/api/users", headers=_basic("wrong", "s3cret")).status_code == 401
    assert c.get("/api/users", headers=_basic("cognimap", "s3cret")).status_code == 200
    assert c.get("/", headers=_basic("cognimap", "s3cret")).status_code == 200
    assert c.get("/static/style.css").status_code == 401
    # Platform health check must work without credentials.
    assert c.get("/api/health").status_code == 200


def test_auth_custom_user(monkeypatch):
    monkeypatch.setenv("COGNIMAP_ACCESS_PASSWORD", "pw")
    monkeypatch.setenv("COGNIMAP_ACCESS_USER", "supervisor")
    c = TestClient(main.app)
    assert c.get("/api/users", headers=_basic("cognimap", "pw")).status_code == 401
    assert c.get("/api/users", headers=_basic("supervisor", "pw")).status_code == 200
