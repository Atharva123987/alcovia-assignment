from fastapi.testclient import TestClient

from app.main import app


def test_app_health_and_admin_auth(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    with TestClient(app) as c:  # runs lifespan: indexes + seed
        assert c.get("/health").json() == {"status": "ok"}
        assert c.get("/admin/ping").status_code == 401
        assert c.get("/admin/ping", headers={"X-Admin-Password": "wrong"}).status_code == 401
        assert c.get("/admin/ping", headers={"X-Admin-Password": ""}).status_code == 401
        assert c.get("/admin/ping", headers={"X-Admin-Password": "s3cret"}).status_code == 200
