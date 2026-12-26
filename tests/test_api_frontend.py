from pathlib import Path

from fastapi.testclient import TestClient

from app.api.gallery import StaticGallery
from app.api.main import create_app
from app.config import Settings


def _make_fake_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><body><div id="root"></div>'
        '<script type="module" src="/assets/app.js"></script></body></html>',
        encoding="utf-8",
    )
    (assets / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (tmp_path / "outside-secret.txt").write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    return dist


def test_self_host_serves_built_spa_with_strict_csp_and_blocks_traversal(tmp_path: Path) -> None:
    dist = _make_fake_dist(tmp_path)
    settings = Settings(
        self_host=True,
        api_web_dist_dir=dist,
        api_gallery_dir=tmp_path / "empty-gallery",
        langfuse_enabled=False,
    )
    app = create_app(settings=settings, gallery=StaticGallery({}))

    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers["content-type"]
        assert '<div id="root"></div>' in root.text
        csp = root.headers["content-security-policy"]
        assert "script-src 'self'" in csp
        assert "'unsafe-inline'" not in csp
        assert "frame-ancestors 'none'" in csp

        # SPA client-side routes fall back to index.html
        for route in ("/gallery", "/settings", "/trust", "/report/job-123"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert '<div id="root"></div>' in resp.text

        # Static assets are served with immutable caching
        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "console.log('ok');" in asset.text
        assert "immutable" in asset.headers["cache-control"]

        # Reserved API paths never fall back to index.html
        missing_api = client.get("/v1/does-not-exist")
        assert missing_api.status_code == 404
        assert missing_api.json()["error"]["code"] == "not_found"

        # Path traversal cannot read files outside web/dist
        traversal = client.get("/..%2Foutside-secret.txt")
        assert "TOP_SECRET_OUTSIDE" not in traversal.text

        # Health endpoint continues to work
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["mode"] == "self-host"


def test_hosted_mode_does_not_serve_spa(tmp_path: Path) -> None:
    dist = _make_fake_dist(tmp_path)
    settings = Settings(
        self_host=False,
        api_web_dist_dir=dist,
        api_gallery_dir=tmp_path / "empty-gallery",
        langfuse_enabled=False,
    )
    app = create_app(settings=settings, gallery=StaticGallery({}))

    with TestClient(app) as client:
        assert client.get("/").status_code == 404
        assert client.get("/healthz").status_code == 200
