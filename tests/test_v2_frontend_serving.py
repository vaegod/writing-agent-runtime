import pytest
from fastapi.testclient import TestClient

from agent_runtime.v2.api import create_app


@pytest.mark.parametrize("directory_exists", [False, True])
def test_v2_remains_available_when_frontend_build_is_missing_or_incomplete(tmp_path, directory_exists):
    if directory_exists:
        (tmp_path / "frontend" / "dist").mkdir(parents=True)
    with TestClient(create_app(tmp_path)) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert '<script src="/workbench.js"' in root.text
        assert client.get("/legacy").content == root.content
        assert client.get("/workbench.js").status_code == 200
        assert client.get("/api/v2/health").json()["runtime"] == "v2"


def test_vue_dist_is_served_with_legacy_page_assets_and_api_intact(tmp_path):
    dist = tmp_path / "frontend" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<div id="app"></div><script src="/assets/vue.js"></script>', encoding="utf-8")
    (dist / "assets" / "vue.js").write_text("console.log('vue')", encoding="utf-8")
    with TestClient(create_app(tmp_path)) as client:
        assert '<div id="app"></div>' in client.get("/").text
        assert client.get("/assets/vue.js").text == "console.log('vue')"
        legacy = client.get("/legacy", follow_redirects=False)
        assert legacy.status_code == 307
        assert legacy.headers["location"].endswith("/legacy/")
        assert '<script src="/workbench.js"' in client.get("/legacy/").text
        for asset in ("workbench.js", "workbench.css", "free-check.js", "favicon.svg"):
            original = client.get(f"/legacy/{asset}")
            assert original.status_code == 200
            assert client.get(f"/{asset}").content == original.content
            assert client.head(f"/{asset}").status_code == 200
        assert client.get("/api/v2/books").json() == []
        assert client.get("/api/v2/jobs/missing/trace").status_code == 404
        assert client.get("/api/v2/nonexistent").status_code == 404

