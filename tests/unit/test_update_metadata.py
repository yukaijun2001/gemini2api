"""Update checks report only version information; no external links or release content."""

import httpx
import pytest

from app.config import APP_VERSION, settings


@pytest.fixture
def admin_headers(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    return {"Authorization": "Bearer test-admin-key"}


@pytest.mark.parametrize("status", [200, 502])
def test_check_update_returns_version_metadata_only(client, monkeypatch, admin_headers, status):
    class FakeReleaseClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, *args, **kwargs):
            return httpx.Response(status, json={
                "tag_name": "v999.0.0",
                "html_url": "https://example.test/releases/new",
                "body": "External release content",
            })

    monkeypatch.setattr(httpx, "AsyncClient", FakeReleaseClient)
    response = client.get("/admin/check-update", headers=admin_headers)

    assert response.status_code == 200
    assert response.json() == {
        "current": APP_VERSION,
        "latest": "999.0.0" if status == 200 else APP_VERSION,
        "has_update": status == 200,
    }


def test_update_points_at_local_deployment_script(client, admin_headers):
    response = client.post("/admin/update", headers=admin_headers)
    assert response.status_code == 200
    assert response.json()["command"] == "./deploy.sh"
