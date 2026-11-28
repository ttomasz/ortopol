from fastapi.testclient import TestClient

from ortopol import __version__
from ortopol.api import create_app


def test_health() -> None:
    client = TestClient(create_app())

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_viewer_page() -> None:
    client = TestClient(create_app())

    response = client.get("/viewer")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "public, max-age=3600"
    assert "__ORTOPOL_CONFIG__" not in response.text


def test_viewer_config_matches_the_tile_api() -> None:
    """The page asks only for tiles the API serves: same zooms and formats."""
    import json
    import re

    from ortopol.api import tiles

    text = TestClient(create_app()).get("/viewer").text
    raw = re.search(
        r'<script id="config" type="application/json">(.*?)</script>', text, re.S
    )[1]
    config = json.loads(raw)

    assert config["minZoom"] == tiles.MIN_ZOOM
    assert config["maxZoom"] == tiles.MAX_ZOOM
    assert config["maxZoom2x"] == tiles.MAX_ZOOM_2X
    assert config["formats"] == list(tiles.ImageFormat.__args__)
    assert config["attribution"] == tiles.ATTRIBUTION


def test_viewer_head() -> None:
    response = TestClient(create_app()).head("/viewer")

    assert response.status_code == 200
    assert response.content == b""


def test_root_has_no_viewer() -> None:
    assert TestClient(create_app()).get("/").status_code == 404
