"""The public tile API's request contract: what is accepted, what is a 400.

No database here: the connection dependency yields ``None``, so a valid request
that reaches a query fails with a 500, and the overlay is still a stub (D38).
These tests pin down the contract around the handlers: routing, methods, status
codes, headers. Rendering against PostGIS and real COGs is in test_serving.py.
"""

import pytest
from fastapi.testclient import TestClient

from ortopol.api import create_app, deps


async def _no_conn():
    yield None


@pytest.fixture
def client() -> TestClient:
    app = create_app()
    app.dependency_overrides[deps.get_conn] = _no_conn
    return TestClient(app, raise_server_exceptions=False)


#: What validation rejects with. A valid request gets anything else.
REJECTED = {400, 404, 405, 422}


@pytest.mark.parametrize(
    "path",
    [
        "/tiles/latest/18/146275/86343.webp",
        "/tiles/sharpest/18/146275/86343.jpg",
        "/tiles/balanced/18/146275/86343.png",
        "/tiles/balanced/12/2285/1349@2x.webp",
        "/tiles/balanced/21/1170210/690690.webp",
        "/tiles/balanced/20/585105/345345@2x.webp",
        "/tiles/balanced/18/146275/86343.webp?as_of=2010-06-01",
        "/tiles/balanced/tilejson.json",
        "/tiles/latest/tilejson.json?format=png&tile_size=512&as_of=2015-01-01",
        "/overlay/balanced/18/146275/86343.png",
        "/overlay/balanced/18/146275/86343@2x.webp",
        "/point/balanced?lon=20.88&lat=52.20&z=19",
    ],
)
def test_valid_requests_are_accepted(client: TestClient, path: str) -> None:
    assert client.get(path).status_code not in REJECTED


@pytest.mark.parametrize(
    "path",
    [
        "/tiles/newest/18/146275/86343.webp",  # unknown ranking
        "/tiles/balanced/18/146275/86343.gif",  # unsupported format
        "/tiles/balanced/18/146275/86343.jpeg",  # one spelling per format
        "/tiles/balanced/18/146275/86343",  # extension required
        "/tiles/balanced/18/146275/86343@3x.webp",  # unknown suffix
        "/tiles/balanced/11/1142/674.webp",  # below the live-mosaic floor
        "/tiles/balanced/22/2340420/1381380.webp",  # above max zoom
        "/tiles/balanced/21/1170210/690690@2x.webp",  # @2x stops one zoom lower
        "/tiles/balanced/12/4096/1349.webp",  # x out of range at z12
        "/tiles/balanced/12/2285/4096.webp",  # y out of range at z12
        "/tiles/balanced/18/146275/86343.webp?as_of=2010-13-01",  # malformed as_of
        "/tiles/balanced/tilejson.json?format=gif",
        "/tiles/balanced/tilejson.json?tile_size=1024",
        "/overlay/balanced/18/146275/86343.jpg",  # overlay needs alpha
        "/overlay/balanced/11/1142/674.png",  # overlay shares the floor
        "/point/balanced?lon=20.88&lat=52.20&z=11",
        "/point/balanced?lon=200&lat=52.20&z=19",
        "/point/balanced?lon=20.88&lat=52.20",  # z required
    ],
)
def test_unsupported_values_are_400(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 400, response.text
    assert response.headers["cache-control"] == "public, max-age=86400"


def test_unknown_paths_are_404(client: TestClient) -> None:
    assert client.get("/tiles/balanced/18/146275").status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/tiles/balanced/18/146275/86343.webp",
        "/tiles/balanced/tilejson.json",
        "/overlay/balanced/18/146275/86343.png",
        "/point/balanced?lon=20.88&lat=52.20&z=19",
    ],
)
def test_head_is_allowed(client: TestClient, path: str) -> None:
    assert client.head(path).status_code != 405


def test_other_methods_are_405(client: TestClient) -> None:
    assert client.post("/tiles/balanced/18/146275/86343.webp").status_code == 405


def test_cors_allows_any_origin(client: TestClient) -> None:
    response = client.get(
        "/tiles/newest/18/146275/86343.webp", headers={"Origin": "https://example.org"}
    )

    assert response.headers["access-control-allow-origin"] == "*"
